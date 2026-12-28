"""Fresh native host installation: concrete callbacks for the durable transaction.

Internal backend, not a public qualified installer yet. The caller must
verify the bundle and obtain fresh host admission/explicit confirmation.
No arbitrary host path, service, cluster or command arguments are accepted.
A failed install never deletes a database or service-writable data tree.
"""
from __future__ import annotations

import grp
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tempfile

import install_database as database
import install_backup as backup
import install_upgrade as upgrade
import install_nginx as nginx
import install_packages as packages
import install_service as services
import install_transaction as tx

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("install_prepare", HERE / "prepare-release.py")
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)
ACCOUNT = "datarelay-control"
ROOT = Path("/opt/datarelay-control")
ETC = Path("/etc/datarelay-control")
STATE = Path("/var/lib/datarelay-control")
RUNTIME = Path("/run/datarelay-control")
LOG = Path("/var/lib/datarelay-control-logs")
LEGACY_LOG = Path("/var/log/datarelay-control")
PGDATA = Path("/var/lib/postgresql/16/drcontrol")
PGCONF = Path("/etc/postgresql/16/drcontrol")
PGUNIT = "postgresql@16-drcontrol.service"
NGINX_DEFAULT = Path("/etc/nginx/sites-enabled/default")
NGINX_DEFAULT_TARGET = "/etc/nginx/sites-available/default"


def exists(path):
    return path.exists() or path.is_symlink()


def recorded_log_path(state):
    """Select the exact original log namespace; never implicitly migrate it."""
    rows = state.get("directories", {})
    paths = [path for path in (LOG, LEGACY_LOG) if str(path) in rows]
    if len(paths) != 1 or rows[str(paths[0])].get("status") != "CREATED":
        raise tx.RecoveryRequired("original operator log directory not uniquely recorded")
    return paths[0]


def account_absent():
    try:
        pwd.getpwnam(ACCOUNT)
    except KeyError:
        pass
    else:
        raise ValueError("existing product account requires reconciliation")
    try:
        grp.getgrnam(ACCOUNT)
    except KeyError:
        pass
    else:
        raise ValueError("existing product group requires reconciliation")


def identity(path):
    info = path.lstat()
    return {"device": info.st_dev, "inode": info.st_ino, "uid": info.st_uid,
            "gid": info.st_gid, "mode": stat.S_IMODE(info.st_mode)}


def same_identity(path, expected):
    return not path.is_symlink() and identity(path) == expected


def read_recorded_file(path, expected, *, limit=1048576):
    """Bytes of a file that still has its recorded inode, owner and mode."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        actual = dict(device=info.st_dev, inode=info.st_ino, uid=info.st_uid,
                      gid=info.st_gid, mode=stat.S_IMODE(info.st_mode))
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or actual != expected:
            raise tx.RecoveryRequired("recorded file identity changed")
        body = stream.read(limit + 1)
    if not 0 < len(body) <= limit:
        raise tx.RecoveryRequired("recorded file size differs")
    return body


def live_tls_state(state):
    """Project the recorded TLS digests onto an operator-regenerated certificate.

    Settings > HTTPS rewrites server.crt and server.key in place, so both keep
    the installed inode, owner and mode while their bytes change. That is an
    ordinary product operation, not install drift. The pair is accepted only
    when both identities still match and the key belongs to the certificate;
    anything else is refused as before. The original receipt is never changed.
    ``tls_regenerated`` marks that the certificate names are the operator's.
    """
    rows = {key: state[key] for key in ("tls_server_crt", "tls_server_key")}
    bodies = {key: read_recorded_file(STATE / "tls" / name, rows[key]["identity"])
              for key, name in (("tls_server_crt", "server.crt"), ("tls_server_key", "server.key"))}
    digests = {key: hashlib.sha256(body).hexdigest() for key, body in bodies.items()}
    if all(digests[key] == rows[key]["sha256"] for key in rows):
        return state
    if not nginx.tls_pair_matches(bodies["tls_server_crt"], bodies["tls_server_key"]):
        raise tx.RecoveryRequired("TLS certificate and key do not match")
    return {**state, "tls_regenerated": True,
            **{key: {**rows[key], "sha256": digests[key]} for key in rows}}


def loopback_pins(state):
    """Certificates the listener may present after a regeneration, else None.

    The protected install-time copy stays valid for a certificate that was
    regenerated but is not yet loaded by nginx. A retained reinstall adopts a
    regenerated certificate as its own, which does not change its names.
    """
    live = live_tls_state(state)
    if live.get("tls_regenerated") is not True:
        return None
    bodies = (read_recorded_file(STATE / "tls/server.crt", live["tls_server_crt"]["identity"]),
              read_recorded_file(ROOT / ".install-tls.crt", state["tls_trust"]["identity"]))
    return tuple(nginx.certificate_der(body) for body in bodies)


def require_unmounted_tree(path):
    with open("/proc/self/mountinfo","r") as stream:
        for line in stream:
            mount=Path(re.sub(r"\\([0-7]{3})",lambda m:chr(int(m[1],8)),line.split()[4]))
            if mount==path or path in mount.parents:
                raise tx.RecoveryRequired("managed tree contains mount")


def protected_uninstall_evidence(root):
    path=tx.protected_dir(uninstall_evidence_dir(root))
    if stat.S_IMODE(path.stat().st_mode)!=0o700:
        raise tx.RecoveryRequired("uninstall evidence directory mode differs")
    return path


def uninstall_evidence_dir(root):
    root=Path(root)
    return root.parent/("."+root.name+"-uninstall")


def archived_release_seal_path(root, sha256):
    if not isinstance(sha256, str) or not tx.DIGEST.fullmatch(sha256):
        raise tx.RecoveryRequired("invalid release seal digest")
    return tx.protected_dir(root) / (".install-release-seal-" + sha256 + ".jsonl")


def read_archived_release_seal(root, sha256, *, required_files=(), remaining_records=None):
    """Read only protected canonical records bound to an existing tree seal."""
    path = archived_release_seal_path(root, sha256)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise tx.RecoveryRequired("untrusted historical release seal archive")
            return prepare.verify_sealed_manifest(stream, sha256, required_files=required_files, remaining_records=remaining_records)
    except (OSError, ValueError) as exc:
        raise tx.RecoveryRequired("historical release seal archive invalid") from exc


def archive_release_seal(root, release, *, expected_identity, sha256, required_files=()):
    """Persist verified hash records before retention; never remove a release.

    Caller holds the lifecycle lock and has admitted the historical receipt.
    The original release identity and seal remain the authority, not a new
    checksum or archive filename. Publication never replaces existing data.
    """
    root = tx.protected_dir(root)
    release = Path(release)
    if release.parent != root / "releases" or not tx.VERSION.fullmatch(release.name):
        raise tx.RecoveryRequired("release archive path outside owned layout")
    tx.protected_dir(release.parent)
    path = archived_release_seal_path(root, sha256)

    def check_identity():
        if not same_identity(release, expected_identity):
            raise tx.RecoveryRequired("historical release identity differs")

    check_identity()
    if exists(path):
        if prepare.sealed_tree_digest(release) != sha256:
            raise tx.RecoveryRequired("historical release seal differs")
        check_identity()
        result = read_archived_release_seal(root, sha256, required_files=required_files)
        tx.sync_dir(root)
        return result

    fd, name = tempfile.mkstemp(prefix=".install-release-seal-tmp-", dir=root)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w+b") as stream:
            total = 0
            for record in prepare.sealed_tree_manifest(release):
                total += len(record)
                if len(record) > 16384 or total > 256 * 1024 * 1024:
                    raise tx.RecoveryRequired("historical release seal archive exceeds limits")
                stream.write(record)
            stream.flush()
            stream.seek(0)
            result = prepare.verify_sealed_manifest(stream, sha256, required_files=required_files)
            check_identity()
            os.fsync(stream.fileno())
        tx.rename_noreplace(temporary, path)
        tx.sync_dir(root)
        if read_archived_release_seal(root, sha256, required_files=required_files) != result:
            raise tx.RecoveryRequired("historical release seal publication differs")
        return result
    finally:
        temporary.unlink(missing_ok=True)


def create_directory(path, uid, gid, mode):
    """Fresh directory only, fixed parent; never chmod/chown an existing path."""
    if exists(path):
        raise FileExistsError("existing install directory")
    path.mkdir(mode=0o700)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
        os.fsync(fd)
        info = os.fstat(fd)
        result = {"device": info.st_dev, "inode": info.st_ino, "uid": info.st_uid,
                  "gid": info.st_gid, "mode": stat.S_IMODE(info.st_mode)}
    finally:
        os.close(fd)
    tx.sync_dir(path.parent)
    return result


def exclusive_file(directory, name, body, *, uid, gid, mode, directory_identity=None):
    """Publish without replacement using a pinned directory descriptor.

    No following a service-created symlink. The caller owns the expected
    directory and checks its identity before and after the operation.
    """
    if Path(name).name != name or name in (".", ".."):
        raise ValueError("invalid fixed file name")
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        actual = {"device":info.st_dev,"inode":info.st_ino,"uid":info.st_uid,
                  "gid":info.st_gid,"mode":stat.S_IMODE(info.st_mode)}
        if directory_identity is not None and actual != directory_identity:
            raise tx.RecoveryRequired("destination directory changed")
        handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         mode, dir_fd=fd)
        with os.fdopen(handle, "wb") as stream:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
        os.fsync(fd)
        return {"device": info.st_dev, "inode": info.st_ino, "uid": uid,
                "gid": gid, "mode": mode}
    finally:
        os.close(fd)


def configure_cluster_files(directory, dropin, hba_body):
    """Write only the newly provisioned cluster configuration as its owner."""
    directory = tx.protected_dir(directory)
    hba = directory / "pg_hba.conf"
    info = hba.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1):
        raise tx.RecoveryRequired("unexpected new cluster HBA")
    conf = directory / "postgresql.conf"
    if conf.is_symlink() or not conf.is_file():
        raise tx.RecoveryRequired("unexpected new cluster configuration")
    # Require the native include path, never append an unverified duplicate.
    import re
    if not re.search(r"(?m)^\s*include_dir\s*=\s*['\"]conf\.d['\"]", conf.read_text()):
        raise tx.RecoveryRequired("cluster configuration lacks conf.d include")
    drop = tx.protected_dir(directory / "conf.d")
    exclusive_file(drop, "datarelay-control.conf", dropin,
                   uid=os.geteuid(), gid=os.getegid(), mode=0o644)
    fd, name = tempfile.mkstemp(prefix=".datarelay-hba-", dir=directory)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o640)
            stream.write(hba_body)
            stream.flush()
            os.fsync(stream.fileno())
        if (hba.lstat().st_dev, hba.lstat().st_ino) != (info.st_dev, info.st_ino):
            raise tx.RecoveryRequired("new cluster HBA identity changed")
        os.replace(temp, hba)
        tx.sync_dir(directory)
    finally:
        temp.unlink(missing_ok=True)


def command(*args, timeout=60):
    return subprocess.run(args, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                          "LC_ALL": "C.UTF-8", "SYSTEMD_PAGER": "cat"},
                          capture_output=True, text=True, timeout=timeout)


def certificate_addresses(observation):
    """Use the machine's actual global unicast addresses for bootstrap SANs."""
    addresses = set()
    for interface in observation:
        for item in interface.get("addr_info", []):
            if item.get("scope") != "global" or item.get("family") not in ("inet", "inet6"):
                continue
            address = ipaddress.ip_address(item["local"])
            if not (address.is_unspecified or address.is_multicast or address.is_link_local):
                addresses.add(str(address))
    return sorted(addresses)


def plan_digest(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def projection_digest(record):
    return hashlib.sha256((json.dumps(record, sort_keys=True, indent=2) + "\n").encode()).hexdigest()


def verified_payload_digest(payload):
    """Bind exact verified extracted content, including the local package inventory."""
    tx.protected_dir(payload)
    listing = payload / "SHA256SUMS"
    prepare.verifier.reject_links(listing)
    before = packages.digest(listing)
    prepare.verifier.verify_inventory(payload)
    if packages.digest(listing) != before:
        raise tx.RecoveryRequired("payload inventory changed during verification")
    return before


def validate_mcp_initial_preparation(preparation, doc, plan, *, release, tree, payload_digest):
    """Exact prepared optional artifact, not activation authority."""
    profile = prepare.verifier.profile_evidence(doc)
    if (set(profile) != set(prepare.verifier.RUNTIME_PROFILE_FIELDS)
            or profile.get("runtime_profile") != "mcp"
            or not isinstance(profile["runtime_profile_lock_sha256"], str)
            or not tx.DIGEST.fullmatch(profile["runtime_profile_lock_sha256"])):
        raise tx.RecoveryRequired("MCP initial artifact profile differs")
    prepare.verifier.require_profile_binding(preparation, doc)
    prepare.verifier.require_profile_binding(plan, doc)
    canonical = preparation.get("canonical", {})
    if (preparation.get("status") != "PREPARED" or preparation.get("phase") != "complete"
            or preparation.get("installation_authorized") is not False
            or canonical.get("installation_authorized") is not False
            or not all(canonical.get(field) is True for field in
                       ("signature_verified", "artifact_integrity_verified", "publisher_trust_pin_verified"))
            or preparation.get("release_path") != str(release)
            or any(preparation.get(k) != doc[k] or canonical.get(k) != doc[k]
                   for k in ("version", "artifact_sha256", "manifest_sha256"))
            or preparation.get("release_tree_sha256") != tree
            or preparation.get("payload_inventory_sha256") != payload_digest
            or not all(isinstance(v, str) and tx.DIGEST.fullmatch(v)
                       for v in (tree, payload_digest, doc["manifest_sha256"]))
            or type(preparation.get("installed_distributions")) is not int
            or preparation["installed_distributions"] <= 0):
        raise tx.RecoveryRequired("MCP initial preparation evidence differs")
    return profile


def committed_mcp_preparation(record, state, *, root=None):
    """Immutable original initial-base projection binds exact preparation."""
    profile = prepare.verifier.profile_evidence(record)
    plan = state.get("install_plan", {})
    preparation = state.get("runtime_preparation")
    if not (profile or prepare.verifier.profile_evidence(plan) or preparation is not None
            or "initial_api_profile" in record or "runtime_preparation_sha256" in record):
        return None
    if (not isinstance(preparation, dict) or not isinstance(plan, dict)
            or record.get("initial_api_profile") != "base"
            or record.get("runtime_preparation_sha256") != projection_digest(preparation)
            or plan_digest(plan) != record["plan_sha256"]):
        raise tx.RecoveryRequired("committed MCP initial preparation binding differs")
    doc = {"version": record["version"], "artifact_sha256": record["artifact_sha256"],
           "manifest_sha256": preparation.get("manifest_sha256"), **profile}
    validate_mcp_initial_preparation(preparation, doc, plan,
        release=Path(preparation.get("release_path", "")), tree=state.get("release_tree_sha256"),
        payload_digest=preparation.get("payload_inventory_sha256"))
    release_path = Path(preparation["release_path"])
    root = ROOT if root is None else Path(root)
    if (release_path != root / "releases" / record["version"]
            or prepare.verifier.profile_evidence(plan) != profile):
        raise tx.RecoveryRequired("committed MCP release identity differs")
    return preparation


def admit_prepared_mcp(release, payload, doc, plan, preparation, *,
                       config, operator_config, expected_revision):
    """Internal pre-effect admission of an authenticated inactive candidate.

    The caller must hold the appropriate lifecycle lock and re-admit the
    result before any future transition. No host action is authorized here.
    """
    import install_mcp_admission as mcp
    prepare.verifier.require_profile_binding(preparation, doc)
    if (preparation.get("status") != "PREPARED" or preparation.get("phase") != "complete"
            or preparation.get("installation_authorized") is not False
            or preparation.get("canonical", {}).get("signature_verified") is not True
            or preparation.get("release_path") != str(release)
            or any(preparation.get(key) != doc[key] for key in
                   ("version", "artifact_sha256", "manifest_sha256"))
            or preparation.get("payload_inventory_sha256") != verified_payload_digest(payload)):
        raise tx.RecoveryRequired("MCP preparation receipt differs")
    return mcp.admit(release, payload, doc, plan,
        expected_tree_sha256=preparation["release_tree_sha256"], config=config,
        operator_config=operator_config, expected_revision=expected_revision,
        verifier=prepare.verifier, sealed_tree_digest=prepare.sealed_tree_digest)


def committed_mcp_history(root, state_dir, *, revision, pending_stage=None):
    """Read the existing committed history under the caller's lifecycle lock."""
    import install_mcp_transition as profile
    original = _committed_install_record_locked(root, state_dir, allow_upgrade=True)
    chain = upgrade.read_chain(root, original)
    if pending_stage is not None:
        if (len(chain) != 1 or chain[-1] != pending_stage
                or pending_stage["phase"] not in ("STAGING", "STAGED")
                or pending_stage["status"] not in ("PREPARING", "PREPARED")):
            raise tx.RecoveryRequired("MCP release staging intent differs")
        chain = []
    active = (chain[-1]["candidate"] if chain[-1]["status"] == "COMMITTED"
              else chain[-1]["source"]) if chain else original
    current = tx.current_target(root)
    if current != "releases/" + active["version"]:
        raise tx.RecoveryRequired("MCP profile current release differs")
    release = root / current
    state = tx.read_json(root / ".install-host.json")
    seals = {original["version"]: (state["release_identity"], state["release_tree_sha256"])}
    for row in chain:
        if row["status"] == "COMMITTED":
            evidence = row["candidate_identity"], row["candidate_tree_sha256"]
            if row["candidate"]["version"] in seals and seals[row["candidate"]["version"]] != evidence:
                raise tx.RecoveryRequired("MCP historical release seal differs")
            seals[row["candidate"]["version"]] = evidence
    expected_identity, expected_digest = seals[active["version"]]
    if not same_identity(release, expected_identity) or prepare.sealed_tree_digest(release) != expected_digest:
        raise tx.RecoveryRequired("MCP effective committed seal differs")
    return profile.history_binding(original, chain, current=current,
        release_tree_sha256=expected_digest, revision=revision)


def owned_directories_confirmed(state):
    if state["account"] != "CREATED":
        return False
    user, group = pwd.getpwnam(ACCOUNT), grp.getgrnam(ACCOUNT)
    if (user.pw_uid != state.get("service_uid") or user.pw_gid != state.get("service_gid")
            or group.gr_gid != user.pw_gid or user.pw_dir != str(STATE)
            or user.pw_shell != "/usr/sbin/nologin"):
        return False
    for path, row in state["directories"].items():
        if row.get("status") != "CREATED" or not same_identity(Path(path), row.get("identity")):
            return False
    return True


def verify_mcp_original_resources(state, *, config, dedicated):
    if not owned_directories_confirmed(state):
        raise tx.RecoveryRequired("profile host account or directory identity differs")
    if (not same_identity(config, state["config_identity"])
            or packages.digest(config) != state["config_sha256"]):
        raise tx.RecoveryRequired("original product configuration differs")
    if dedicated:
        if (state.get("cluster") != "BOOTSTRAPPED"
                or not same_identity(PGDATA, state["pgdata_identity"])
                or not same_identity(PGCONF, state["pgconf_identity"])):
            raise tx.RecoveryRequired("original dedicated database identity differs")
    elif state.get("external_admitted") is not True:
        raise tx.RecoveryRequired("original external database admission missing")
    site_receipt = tx.read_json(ROOT / ".install-nginx.json")
    site_info, site_digest = services.checked_file(nginx.NGINX_DIR / nginx.SITE)
    if (site_receipt.get("schema_version") != 1
            or (site_info.st_dev, site_info.st_ino) != (site_receipt.get("device"), site_receipt.get("inode"))
            or site_digest != site_receipt.get("sha256")):
        raise tx.RecoveryRequired("original nginx ownership differs")
    state = live_tls_state(state)
    for path, key in ((ROOT / ".install-tls.crt", "tls_trust"),
                      (STATE / "tls/server.crt", "tls_server_crt"),
                      (STATE / "tls/server.key", "tls_server_key")):
        row = state[key]
        if not same_identity(path, row["identity"]) or packages.digest(path) != row["sha256"]:
            raise tx.RecoveryRequired("original TLS ownership differs")


def native_mcp_host(payload, doc, plan, preparation=None, *, operator_config, expected_revision, pending_stage=None):
    """Build the private same-release adapter from authenticated input.

    The caller supplies the output of existing signed-bundle verification.
    The immutable committed install supplies preparation evidence; a
    caller-supplied copy, if any, must match. No public dispatcher invokes
    this adapter. Initial qualification is deliberately limited to an
    already committed first-release MCP-capable base runtime, with an
    explicitly provisioned optional schema. Configuration staging and
    activation are distinct confirmed operations.
    """
    from copy import deepcopy
    import install_mcp_admission as admission
    import install_mcp_host as profile
    doc, plan, preparation = deepcopy((doc, plan, preparation))
    if os.geteuid() != 0 or prepare.verifier.profile_evidence(doc).get("runtime_profile") != "mcp":
        raise tx.RecoveryRequired("authenticated MCP-capable host required")
    release = ROOT / "releases" / doc["version"]
    config = ETC / database.ENV_NAME
    dedicated = plan["mode"] == "dedicated"
    issuer = admission.https_issuer(plan)

    def context():
        # All context/observations within an effect transaction run under
        # the existing lifecycle lock. Never accept a different active release.
        history = committed_mcp_history(ROOT, STATE, revision=expected_revision, pending_stage=pending_stage)
        if (history["version"] != doc["version"] or history["artifact_sha256"] != doc["artifact_sha256"]
                or history["mode"] != plan["mode"]):
            raise tx.RecoveryRequired("effective profile release differs")
        state = tx.read_json(ROOT / ".install-host.json")
        original_plan = state["install_plan"]
        original_record = _committed_install_record_locked(ROOT, STATE, allow_upgrade=True)
        original_preparation = committed_mcp_preparation(original_record, state)
        if (original_preparation is None
                or plan_digest(original_plan) != history["original_plan_sha256"]
                or state.get("migration_verified") is not True or state.get("health_verified") is not True
                or state.get("nginx_activation") != "ACTIVE"):
            raise tx.RecoveryRequired("original profile host plan differs")
        chain = upgrade.read_chain(ROOT, original_record)
        if pending_stage is not None:
            chain = chain[:-1]
        bridge = None
        stored_preparation = original_preparation
        expected_plan = original_plan
        if chain:
            from install_mcp_switch import terminal_binding
            if len(chain) != 1:
                raise tx.RecoveryRequired("multiple release profile bridges not qualified")
            event = chain[-1]
            bridge = terminal_binding(event)
            if bridge["active"] != upgrade.release_identity(doc["version"], doc["artifact_sha256"]):
                raise tx.RecoveryRequired("profile bridge effective release differs")
            if event["status"] == "COMMITTED":
                stored_preparation = event["mcp_compatibility"]["candidate_preparation"]
                expected_plan = {**original_plan, **prepare.verifier.profile_evidence(doc)}
        if ((preparation is not None and stored_preparation != preparation)
                or stored_preparation["release_path"] != str(release) or expected_plan != plan):
            raise tx.RecoveryRequired("effective profile preparation differs")
        verify_mcp_original_resources(state, config=config, dedicated=dedicated)
        evidence = admit_prepared_mcp(release, payload, doc, plan, stored_preparation, config=config,
            operator_config=operator_config, expected_revision=expected_revision)
        if bridge is not None and evidence != bridge["effective_admission"]:
            raise tx.RecoveryRequired("effective profile admission differs from release bridge")
        options = dict(directory_identity=state["directories"][str(ETC)]["identity"],
            service_gid=state["service_gid"], dedicated=dedicated,
            systemd=services.SYSTEMD, tmpfiles=services.TMPFILES_DIR,
            replacements=state.get("unit_repair", {}).get("files", []))
        # Resource observation/staging independently validates the optional
        # config receipt. The shared context must also support its first
        # explicit publication, before an optional receipt exists.
        result = dict(history=history, admission=evidence, options=options)
        if bridge is not None:
            import install_mcp_resources as resources
            owner = bridge["ownership_admission"]
            receipt = resources.inspect(ETC, ROOT, owner,
                directory_identity=options["directory_identity"], service_gid=options["service_gid"])
            if upgrade.digest(receipt) != bridge["configuration_receipt_sha256"]:
                raise tx.RecoveryRequired("profile bridge configuration receipt differs")
            # Existing ownership remains bound to the original admission.
            # Identical optional unit bytes are mandatory across releases.
            original_release = ROOT / "releases" / original_record["version"]
            if (not same_identity(original_release, state["release_identity"])
                    or prepare.sealed_tree_digest(original_release) != state["release_tree_sha256"]
                    or upgrade.unit_transition(original_release, release, dedicated=dedicated, with_mcp=True)):
                raise tx.RecoveryRequired("profile bridge original unit ownership differs")
            result.update(ownership_admission=owner, release_bridge_sha256=bridge["upgrade_receipt_sha256"])
        return result

    def health(selected):
        return nginx.verify_profile_https(port=nginx.live_https_port(plan), server_name=plan["server_name"],
            cert=ROOT / ".install-tls.crt", issuer=issuer, enabled=selected == "mcp",
            pins=loopback_pins(tx.read_json(ROOT / ".install-host.json")))

    return profile.ProfileHost(release, ETC, ROOT, dedicated=dedicated, context=context, health=health,
                               observation_only=pending_stage is not None)


def resource_receipt_digests(root):
    return {name: projection_digest(tx.read_json(root / name)) for name in
            (".install-packages.json", ".install-units.json", ".install-nginx.json")}


def committed_install_record(root, state_dir):
    """Historical committed evidence for lifecycle admission, not live health.

    No repair, restore or write is authorized by this reader. Callers must
    separately reconcile live state and the authenticated candidate.
    """
    with tx.exclusive(root) as root:
        return _committed_install_record_locked(root, state_dir)


def _committed_install_record_locked(root, state_dir, *, allow_current_repair=False,
                                     allow_unit_repair=False, allow_runtime_repair=False,
                                     allow_restore=False, allow_upgrade=False, allow_retention=False, retained_evidence=None):
    """Caller holds the lifecycle lock."""
    if exists(uninstall_evidence_dir(root)) and retained_evidence is None:
        raise tx.RecoveryRequired("uninstall evidence requires separate reconciliation")
    journal = tx.read_json(root / ".install-transaction.json")
    host = tx.read_json(root / ".install-host.json")
    phases=tx.PHASES
    if journal.get("operation")=="retained-reinstall":
        from install_reinstall import PHASES,verify_epoch
        phases=PHASES
        verify_epoch(root,journal,host,pending_evidence=retained_evidence)
    elif journal.get("operation")!="install" or retained_evidence is not None:
        raise tx.RecoveryRequired("invalid installation epoch operation")
    if (journal.get("schema_version") != 1
            or journal.get("status") != "COMMITTED"
            or journal.get("phases") != [{"name": name, "status": "APPLIED"} for name in phases]
            or host.get("schema_version") != 1 or host.get("final_state") != "VERIFIED"
            or any(journal.get(k) != host.get(k) for k in ("version", "artifact_sha256", "plan_sha256"))):
        raise tx.RecoveryRequired("committed installation evidence missing")
    tx.validate_identity(journal["version"], journal["artifact_sha256"], journal["mode"], journal["plan_sha256"])
    repair = host.get("current_repair")
    if repair is not None and (not isinstance(repair, dict) or
            (repair.get("status") != "VERIFIED" and not allow_current_repair)):
        raise tx.RecoveryRequired("current repair requires reconciliation")
    unit_repair = host.get("unit_repair")
    if unit_repair is not None and (not isinstance(unit_repair, dict)
            or any(unit_repair.get(k) != journal.get(k) for k in ("version", "artifact_sha256", "plan_sha256"))
            or unit_repair.get("status") not in ("PUBLISHING", "RECOVERY_REQUIRED", "VERIFIED")
            or not isinstance(unit_repair.get("files"), list)
            or (unit_repair["status"] != "VERIFIED" and not allow_unit_repair)):
        raise tx.RecoveryRequired("unit repair requires reconciliation")
    runtime_repair = host.get("runtime_repair")
    if runtime_repair is not None and (not isinstance(runtime_repair, dict)
            or any(runtime_repair.get(k) != journal.get(k) for k in ("version", "artifact_sha256", "plan_sha256"))
            or runtime_repair.get("status") not in ("STARTING", "RECOVERY_REQUIRED", "VERIFIED")
            or (runtime_repair["status"] != "VERIFIED" and not allow_runtime_repair)):
        raise tx.RecoveryRequired("runtime repair requires reconciliation")
    restore = host.get("restore")
    if restore is not None and (not isinstance(restore, dict)
            or any(restore.get(k) != journal.get(k) for k in ("version","artifact_sha256","plan_sha256"))
            or restore.get("status") not in ("RUNNING","RECOVERY_REQUIRED","VERIFIED")
            or (restore["status"] != "VERIFIED" and not allow_restore)):
        raise tx.RecoveryRequired("restore requires reconciliation")
    upgrade_path = root / upgrade.RECEIPT
    if exists(upgrade_path):
        chain = upgrade.read_chain(root, journal)
        pending=tuple(kind for kind,allowed in (
            ("current_repair",allow_current_repair),("runtime_repair",allow_runtime_repair),
            ("unit_repair",allow_unit_repair),("restore",allow_restore),("retention",allow_retention)) if allowed)
        upgrade.maintenance_records(chain[-1],allow_pending=pending)
        if (len(chain)>1 or chain[-1]["phase"] not in ("STAGING", "STAGED")) and not allow_upgrade:
            raise tx.RecoveryRequired("upgrade transition requires reconciliation")
    if host.get("resource_receipts") != resource_receipt_digests(root):
        raise tx.RecoveryRequired("committed resource receipt changed")
    directory = os.open(state_dir, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        expected = host["directories"][str(state_dir)]
        if (expected.get("status") != "CREATED" or
                (info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) !=
                tuple(expected["identity"][k] for k in ("device", "inode", "uid", "gid", "mode"))):
            raise tx.RecoveryRequired("install-state directory identity changed")
        fd = os.open("install-state.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            expected = host["state_file"]
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    (info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) !=
                    tuple(expected[k] for k in ("device", "inode", "uid", "gid", "mode"))):
                raise tx.RecoveryRequired("install-state file identity changed")
            body = stream.read(65537)
        if len(body) > 65536 or hashlib.sha256(body).hexdigest() != host.get("projection_sha256"):
            raise tx.RecoveryRequired("install-state content changed")
        record = json.loads(body)
        if (record.get("schema_version") != 2 or record.get("status") != "INSTALL_VERIFIED"
                or record.get("result") != "success"
                or any(record.get(k) != journal.get(k) for k in ("version", "artifact_sha256", "plan_sha256", "mode"))):
            raise tx.RecoveryRequired("install-state transaction binding mismatch")
        committed_mcp_preparation(record, host, root=root)
        return record
    finally:
        os.close(directory)

def original_install_plan(root, state_dir):
    """Recover the original non-secret plan from committed evidence."""
    with tx.exclusive(root) as root:
        # A pending pointer repair must not prevent read-only recovery of
        # its original plan. The effect entrypoint separately binds intent.
        record = _committed_install_record_locked(root, state_dir, allow_current_repair=True,
                                                 allow_unit_repair=True, allow_runtime_repair=True,
                                                 allow_restore=True,allow_upgrade=True,allow_retention=True)
        plan = tx.read_json(root / ".install-host.json").get("install_plan")
        if not isinstance(plan, dict) or plan_digest(plan) != record["plan_sha256"]:
            raise tx.RecoveryRequired("original install plan unavailable or changed")
        return plan


def uninstall_original_plan(root,doc,*,retained_stage=False):
    """Recover only the immutable original plan from a protected uninstall receipt."""
    evidence=protected_uninstall_evidence(root)
    with tx.exclusive(evidence):
        row=tx.read_json(evidence/"receipt.json")
        plan=row["plan"]
        if (row.get("schema_version")!=1 or plan.get("root")!=str(root)
                or plan.get("original")!=upgrade.release_identity(doc["version"],doc["artifact_sha256"])
                or upgrade.digest({k:v for k,v in plan.items() if k!="uninstall_plan_sha256"})!=plan["uninstall_plan_sha256"]):
            raise tx.RecoveryRequired("uninstall original plan binding differs")
        moved=evidence/"retained-root"
        if retained_stage:
            staged=tx.read_json(evidence/"reinstall.json")
            if (row["phase"]!="COMPLETE" or staged["plan"]["uninstall_receipt_sha256"]!=upgrade.digest(row)):
                raise tx.RecoveryRequired("retained stage original receipt differs")
            selected=moved
        else:
            if exists(root) and exists(moved):
                raise tx.RecoveryRequired("uninstall root reappeared")
            selected=root if exists(root) else moved
        if not exists(selected) or not same_identity(selected,plan["root_identity"]):
            raise tx.RecoveryRequired("uninstall original root identity differs")
        path=selected/".install-host.json"
        state=tx.read_json(path)
        binding=next((item for item in plan["root_inventory"] if item["name"]==path.name),None)
        original=state.get("install_plan")
        if (binding is None or not same_identity(path,binding["identity"])
                or upgrade.digest(state)!=binding["receipt_sha256"] or not isinstance(original,dict)
                or any(state.get(k)!=v for k,v in (("version",doc["version"]),("artifact_sha256",doc["artifact_sha256"]),
                    ("plan_sha256",plan["install_plan_sha256"])))
                or plan_digest(original)!=plan["install_plan_sha256"] or original.get("mode")!=plan["mode"]):
            raise tx.RecoveryRequired("uninstall original plan unavailable or changed")
        return original


def interrupted_install_plan(root, doc):
    """Read an exact interrupted fresh-install plan; never admit a committed install."""
    with tx.exclusive(root) as root:
        journal=tx.read_json(root/".install-transaction.json")
        state=tx.read_json(root/".install-host.json")
        plan=state.get("install_plan")
        if (journal.get("schema_version")!=1 or journal.get("operation")!="install"
                or journal.get("status") not in ("INSTALLING","ROLLING_BACK","RECOVERY_REQUIRED")
                or state.get("schema_version")!=1 or not isinstance(plan,dict)
                or any(journal.get(k)!=v or state.get(k)!=v for k,v in (
                    ("version",doc["version"]),("artifact_sha256",doc["artifact_sha256"]),
                    ("plan_sha256",plan_digest(plan))))
                or journal.get("mode")!=plan.get("mode")):
            raise tx.RecoveryRequired("interrupted original install plan differs")
        tx.validate_identity(doc["version"],doc["artifact_sha256"],plan["mode"],plan_digest(plan))
        return plan


class FreshHost:
    def __init__(self, payload, workspace, doc, plan, trust, *, database_url=None):
        if os.geteuid() != 0:
            raise ValueError("host backend requires root")
        if any(prepare.verifier.profile_evidence(source) for source in (doc, plan)):
            raise tx.RecoveryRequired("optional MCP host lifecycle not qualified")
        # Never allow a base lifecycle to overlook a partial or committed
        # optional configuration operation. Its receipt needs reconciliation
        # through the dedicated profile lifecycle, not ordinary base repair.
        from install_mcp_resources import CONFIG, RECEIPT, DROPIN_RECEIPT
        from install_mcp_transition import RECEIPT as TRANSITION
        if any(exists(path) for path in (ROOT / RECEIPT, ETC / CONFIG, ROOT / TRANSITION, ROOT / DROPIN_RECEIPT)):
            raise tx.RecoveryRequired("optional MCP configuration requires profile lifecycle reconciliation")
        self._initialize(payload, workspace, doc, plan, trust, database_url=database_url)

    def _initialize(self, payload, workspace, doc, plan, trust, *, database_url):
        if plan["mode"] not in ("dedicated", "external") or (database_url is None) != (plan["mode"] == "dedicated"):
            raise ValueError("database mode mismatch")
        tx.validate_identity(doc["version"], doc["artifact_sha256"], plan["mode"], plan_digest(plan))
        self.payload, self.workspace, self.doc, self.plan, self.trust = payload, workspace, doc, plan, trust
        self.database_url = database.validate_url(database_url) if database_url is not None else None
        packages.planner.validate_mode_actions(plan["packages"], plan["mode"])
        self.release = ROOT / "releases" / doc["version"]
        self.config = ETC / database.ENV_NAME
        self.dedicated = plan["mode"] == "dedicated"
        self.units = services.NativeServices(self.release, dedicated=self.dedicated)
        self.receipt = ROOT / ".install-host.json"

    def checked(self, *args, timeout=60):
        result = command(*args, timeout=timeout)
        if result.returncode:
            raise RuntimeError("native host command failed: " + Path(args[0]).name)
        return result.stdout.strip()

    def read(self):
        return tx.read_json(self.receipt)

    def save(self, value):
        tx.atomic_json(self.receipt, value)

    def update(self, **values):
        state = self.read()
        state.update(values)
        self.save(state)

    def initial_runtime_profile(self):
        return {}

    def begin(self):
        """Record admission and create the protected journal root, no reuse."""
        allowed = {"mode", "http_port", "https_port", "pg_port", "api_port", "server_name",
                   "shared_nginx_ports", "packages", "installation_authorized", "requires_activation_checks"}
        profile = self.initial_runtime_profile()
        if set(self.plan) != allowed | set(profile) or any(set(row) != {"package", "previous", "candidate"}
                                             for row in self.plan["packages"]):
            raise ValueError("unrecognized original install plan fields")
        if exists(uninstall_evidence_dir(ROOT)):
            raise tx.RecoveryRequired("previous uninstall evidence requires reconciliation")
        account_absent()
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        for path in (ROOT, ETC, STATE, RUNTIME, LOG, LEGACY_LOG):
            if exists(path):
                raise ValueError("existing product path requires repair or reconciliation")
        if self.dedicated and any(exists(p) for p in (PGDATA, PGCONF)):
            raise ValueError("existing dedicated cluster requires reconciliation")
        tx.protected_dir(ROOT.parent)
        tx.protected_dir(LOG.parent)
        ROOT.mkdir(mode=0o755)
        tx.sync_dir(ROOT.parent)
        self.save({"schema_version": 1, "version": self.doc["version"],
                   "artifact_sha256": self.doc["artifact_sha256"],
                   "plan_sha256": plan_digest(self.plan), "install_plan": self.plan,
                   "directories": {},
                   "nginx_existed": shutil.which("nginx") is not None,
                   "account": "ABSENT", "cluster": "ABSENT"})

    def apply_packages(self):
        return packages.apply_packages(self.payload, self.workspace, ROOT, self.plan["packages"],
                                       mode=self.plan["mode"])

    def compensate_packages(self):
        return packages.compensate_packages(ROOT)

    def add_directory(self, path, uid, gid, mode):
        state = self.read()
        key = str(path)
        if key in state["directories"] or exists(path):
            raise tx.RecoveryRequired("directory already present")
        state["directories"][key] = {"status": "CREATING"}
        self.save(state)
        info = create_directory(path, uid, gid, mode)
        state["directories"][key] = {"status": "CREATED", "identity": info}
        self.save(state)

    def verify_directory(self, path):
        row = self.read()["directories"].get(str(path), {})
        if row.get("status") != "CREATED" or not same_identity(path, row.get("identity")):
            raise tx.RecoveryRequired("directory identity not confirmed")
        return row["identity"]

    def directories(self):
        account_absent()
        self.update(account="CREATING_GROUP")
        self.checked("/usr/sbin/groupadd", "--system", ACCOUNT)
        gid = grp.getgrnam(ACCOUNT).gr_gid
        self.update(account="CREATING_USER", service_gid=gid)
        self.checked("/usr/sbin/useradd", "--system", "--gid", ACCOUNT, "--no-create-home",
                     "--home-dir", str(STATE), "--shell", "/usr/sbin/nologin", ACCOUNT)
        user = pwd.getpwnam(ACCOUNT)
        if (user.pw_uid == 0 or user.pw_gid != gid or user.pw_dir != str(STATE)
                or user.pw_shell != "/usr/sbin/nologin"):
            raise tx.RecoveryRequired("service account identity mismatch")
        self.update(account="CREATED", service_uid=user.pw_uid, service_gid=gid)
        for path, uid, group, mode in (
            (ROOT / "releases", 0, 0, 0o755), (ETC, 0, gid, 0o750),
            (ETC / "env.d", 0, 0, 0o750), (LOG, 0, 0, 0o750),
            (STATE, user.pw_uid, gid, 0o750),
            (STATE / "plugins", user.pw_uid, gid, 0o750),
            (STATE / "archive", user.pw_uid, gid, 0o750),
            (STATE / "backup-temp", user.pw_uid, gid, 0o750),
            (STATE / "tls", user.pw_uid, gid, 0o700),
            (STATE / "backups", 0, 0, 0o700),
            # Native nginx apply queue and helper-owned active site (root ancestors).
            (nginx.APPLY_DIR, 0, gid, 0o750),
            (nginx.APPLY_DIR / "requests", user.pw_uid, gid, 0o700),
            (nginx.APPLY_DIR / "staging", user.pw_uid, gid, 0o700),
            (nginx.APPLY_DIR / "results", 0, gid, 0o750),
            (nginx.APPLY_DIR / "journal", 0, 0, 0o700),
            (nginx.APPLY_DIR / "site", 0, 0, 0o755),
        ):
            if path == LOG:
                tx.protected_dir(path.parent)
            self.add_directory(path, uid, group, mode)
        # InaccessiblePaths in the units must exist before migration.
        state_identity = self.verify_directory(STATE)
        identity_state = exclusive_file(STATE, "install-state.json",
            b'{"status":"INSTALLING"}\n', uid=0, gid=0, mode=0o600,
            directory_identity=state_identity)
        self.update(state_file=identity_state)
        return same_identity(STATE / "install-state.json", identity_state)

    def owned_directories_confirmed(self, state):
        return owned_directories_confirmed(state)

    def compensate_directories(self):
        # Never recursively erase service-writable data or remove an OS
        # account whose effects are not fully understood. Keep the receipt.
        state = self.read()
        if state["account"] == "ABSENT" and not state["directories"]:
            return True
        if not self.owned_directories_confirmed(state):
            return False
        # Do not delete the account or any directory, even if empty.
        if state.get("state_file"):
            if not self.compensate_install_state():
                return False
        return tx.Compensation.RETAINED

    def prepare_release(self):
        self.verify_directory(ROOT / "releases")
        self.update(release_status="PREPARING")
        result = prepare.prepare_candidate(self.release, self.payload, self.doc, **self.trust)
        tree = prepare.sealed_tree_digest(self.release)
        extra = {}
        if self.initial_runtime_profile():
            preparation = {"status": "PREPARED", "phase": "complete",
                "installation_authorized": False,
                **{key: self.doc[key] for key in ("version", "artifact_sha256", "manifest_sha256")},
                **result}
            validate_mcp_initial_preparation(preparation, self.doc, self.plan,
                release=self.release, tree=tree, payload_digest=verified_payload_digest(self.payload))
            extra["runtime_preparation"] = preparation
        self.update(release_status="PREPARED", release_identity=identity(self.release),
                    installed_distributions=result["installed_distributions"],
                    release_tree_sha256=tree, **extra)
        return result["canonical"]["signature_verified"] is True

    def compensate_release(self):
        # Preserve incomplete or changed release candidates for reconciliation.
        if not exists(self.release):
            return True
        state = self.read()
        if (state.get("release_status") == "PREPARED"
                and same_identity(self.release, state.get("release_identity"))):
            return tx.Compensation.RETAINED
        return False

    def configuration(self):
        state = self.read()
        self.verify_directory(ETC)
        path = database.create_config(self.release, ETC, http=self.plan["http_port"],
            https=self.plan["https_port"], pg_port=self.plan["pg_port"],
            database_url=self.database_url, service_gid=state["service_gid"])
        self.update(config_identity=identity(path), config_sha256=packages.digest(path))
        return same_identity(path, self.read()["config_identity"])

    def compensate_configuration(self):
        # Secrets are not deleted implicitly; keep recovery evidence.
        if not exists(self.config):
            return True
        if same_identity(self.config, self.read().get("config_identity")):
            return tx.Compensation.RETAINED
        return False

    def cluster_state(self):
        result = json.loads(self.checked("/usr/bin/pg_lsclusters", "--json"))
        if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
            raise tx.RecoveryRequired("unrecognized cluster inventory")
        rows = []
        for row in result:
            if str(row.get("version")) != "16" or row.get("cluster") != "drcontrol":
                continue
            # postgresql-common's Perl cluster_info emits integer 0/1.
            # Normalize at the observation boundary, not at lifecycle gates.
            running = row.get("running")
            if type(running) is int and running in (0, 1):
                running = bool(running)
            if type(running) is not bool:
                raise tx.RecoveryRequired("unrecognized cluster running state")
            rows.append({**row, "running": running})
        return rows

    def verify_external_config(self):
        state = self.read()
        self.verify_directory(ETC)
        if (not same_identity(self.config, state.get("config_identity"))
                or packages.digest(self.config) != state.get("config_sha256")):
            raise tx.RecoveryRequired("external configuration changed")
        values = database.read_config(self.release, self.config)
        if values["DATABASE_URL"] != self.database_url:
            raise tx.RecoveryRequired("external database target differs from admitted configuration")

    def database(self):
        if not self.dedicated:
            self.verify_external_config()
            report = database.admit_database(self.release, self.config)
            if report["ok"] is not True:
                return False
            self.update(external_admitted=True)
            return True
        if self.cluster_state() or any(exists(p) for p in (PGDATA, PGCONF)):
            raise tx.RecoveryRequired("dedicated cluster already exists")
        self.update(cluster="CREATING")
        self.checked("/usr/bin/pg_createcluster", "16", "drcontrol",
            "-p", str(self.plan["pg_port"]), "--datadir", str(PGDATA),
            "--socketdir", "/var/run/postgresql", "--start-conf=auto", "--",
            "--auth-local=peer", "--auth-host=scram-sha-256", timeout=180)
        rows = self.cluster_state()
        if (len(rows) != 1 or int(rows[0]["port"]) != self.plan["pg_port"]
                or rows[0].get("pgdata") != str(PGDATA) or rows[0].get("running")):
            raise tx.RecoveryRequired("new dedicated cluster not confirmed")
        for directory in (PGDATA, PGCONF):
            if directory.is_symlink() or not directory.is_dir():
                raise tx.RecoveryRequired("unexpected dedicated cluster path")
        self.update(cluster="CREATED", pgdata_identity=identity(PGDATA), pgconf_identity=identity(PGCONF))
        source = self.release / "packaging/native/postgres"
        # Ubuntu postgresql-common owns its new config tree as postgres.
        # Do not execute privileged file writes through that mutable tree.
        # The fixed-path writer runs as postgres with the verified input.
        postgres = pwd.getpwnam("postgres")
        for directory in (PGDATA, PGCONF):
            if directory.stat().st_uid != postgres.pw_uid:
                raise tx.RecoveryRequired("unexpected cluster ownership")
        script = ("import json,sys;from pathlib import Path;"
                  "sys.path.insert(0," + repr(str(self.release / "native-install/lib")) + ");"
                  "from install_host import configure_cluster_files;"
                  "v=json.load(sys.stdin);configure_cluster_files(Path(v['directory']),"
                  "v['dropin'].encode(),v['hba'].encode())")
        result = subprocess.run(["/usr/sbin/runuser", "-u", "postgres", "--",
                                 "/usr/bin/python3.12", "-I", "-B", "-c", script],
                                env=database.clean_env(), text=True, capture_output=True,
                                timeout=30, input=json.dumps({"directory":str(PGCONF),
                                  "dropin":(source/"drcontrol.conf").read_text(),
                                  "hba":(source/"pg_hba.conf").read_text()}))
        if result.returncode:
            raise RuntimeError("dedicated cluster configuration failed")
        self.checked("/usr/bin/systemctl", "start", PGUNIT, timeout=120)
        check = database.bootstrap_cluster(self.release, self.config,
            socket_dir=Path("/run/postgresql"), data_directory=PGDATA,
            port=self.plan["pg_port"], administrator="postgres")
        self.update(cluster="BOOTSTRAPPED")
        return check["restricted"] is True

    def compensate_database(self):
        if not self.dedicated:
            # Never delete or downgrade external database objects.
            return (tx.Compensation.RETAINED if self.read().get("migration_started", False)
                    else True)
        state = self.read()
        if state["cluster"] == "ABSENT":
            return not self.cluster_state() and not any(exists(p) for p in (PGDATA, PGCONF))
        if state["cluster"] not in ("CREATED", "BOOTSTRAPPED", "STOPPING_RETAINED", "STOPPED_RETAINED"):
            return False
        def observed():
            if (not same_identity(PGDATA, state["pgdata_identity"]) or
                    not same_identity(PGCONF, state["pgconf_identity"])):
                raise tx.RecoveryRequired("dedicated cluster identity changed")
            rows = self.cluster_state()
            if (len(rows) != 1 or int(rows[0]["port"]) != self.plan["pg_port"]
                    or rows[0].get("pgdata") != str(PGDATA)
                    or not isinstance(rows[0].get("running"), bool)):
                raise tx.RecoveryRequired("dedicated cluster inventory changed")
            return rows[0]["running"]
        if observed():
            self.update(cluster="STOPPING_RETAINED")
            self.checked("/usr/bin/systemctl", "stop", PGUNIT, timeout=120)
        if observed():
            raise tx.RecoveryRequired("dedicated cluster still running")
        self.update(cluster="STOPPED_RETAINED")
        # Not restored to absent. Only a confirmed stopped owned cluster
        # permits non-destructive earlier cleanup. No pg_dropcluster.
        return tx.Compensation.RETAINED

    def migrate(self):
        if not self.dedicated:
            if self.read().get("external_admitted") is not True:
                raise tx.RecoveryRequired("external database admission missing")
            self.verify_external_config()
        self.update(migration_started=True)
        if self.units.migrate() is not True:
            return False
        self.update(migration_verified=True)
        return True

    def compensate_migration(self):
        # Stop in-flight migration. External schema effects cannot be undone
        # automatically. Dedicated cluster compensation preserves its data.
        if not self.units.stop_migration():
            return False
        return True if self.dedicated else tx.Compensation.RETAINED

    def candidate_python(self, code, *args, timeout=30):
        # Root executes only the already verified, immutable release with
        # isolated Python import paths. No system Python dependency on app.
        return self.checked(str(self.release / "venv/bin/python"), "-I", "-B", "-c",
            "import sys;sys.path[:0]=[" + repr(str(self.release)) + "," +
            repr(str(self.release / "native-install/lib")) + "];" + code,
            *args, timeout=timeout)

    def initial_nginx(self):
        self.verify_directory(STATE)
        self.verify_directory(STATE / "tls")
        state = self.read()
        cert, key = STATE / "tls/server.crt", STATE / "tls/server.key"
        addresses = certificate_addresses(json.loads(self.checked("/usr/sbin/ip", "-j", "address", "show")))
        with tempfile.TemporaryDirectory(prefix=".initial-tls-", dir=ROOT) as directory:
            self.candidate_python(
                "import json;from pathlib import Path;from install_nginx import generate_material;"
                "generate_material(Path(sys.argv[1]),server_name=sys.argv[2],addresses=json.loads(sys.argv[3]))",
                directory, self.plan["server_name"], json.dumps(addresses))
            for path, mode in ((cert, 0o644), (key, 0o600)):
                dest_identity = self.verify_directory(path.parent)
                body = (Path(directory) / path.name).read_bytes()
                published = exclusive_file(path.parent, path.name, body,
                               uid=state["service_uid"], gid=state["service_gid"], mode=mode,
                               directory_identity=dest_identity)
                self.update(**{"tls_" + path.name.replace(".", "_"):
                    {"identity": published, "sha256": hashlib.sha256(body).hexdigest()}})
            # Trust the protected copy of the generated certificate, not a
            # subsequently replaceable file in the service-owned TLS directory.
            body = (Path(directory)/"server.crt").read_bytes()
            trust_identity = exclusive_file(ROOT, ".install-tls.crt", body,
                           uid=0, gid=0, mode=0o644)
            self.update(tls_trust={"identity": trust_identity, "sha256": hashlib.sha256(body).hexdigest()})
        body = self.candidate_python(
            "import json;from install_nginx import render_site;"
            "print(render_site(**json.loads(sys.argv[1])))",
            json.dumps(dict(http=self.plan["http_port"], https=self.plan["https_port"],
                api=self.plan["api_port"], pg=self.plan["pg_port"], server_name=self.plan["server_name"],
                cert=str(cert), key=str(key), ipv6=bool(Path("/proc/net/if_inet6").read_text().strip()))))
        if not state["nginx_existed"]:
            if exists(NGINX_DEFAULT):
                if not NGINX_DEFAULT.is_symlink() or os.readlink(NGINX_DEFAULT) != NGINX_DEFAULT_TARGET:
                    raise tx.RecoveryRequired("unexpected nginx default site")
                self.update(default_site="REMOVING")
                NGINX_DEFAULT.unlink()
                tx.sync_dir(NGINX_DEFAULT.parent)
                self.update(default_site="REMOVED")
        site_dir = nginx.ACTIVE_SITE.parent
        site_identity = self.verify_directory(site_dir)
        if not (exists(nginx.ACTIVE_SITE) or exists(nginx.ACTIVE_STATE)):
            active_site = exclusive_file(site_dir, nginx.ACTIVE_SITE.name, body.encode("utf-8"),
                                         uid=0, gid=0, mode=0o644, directory_identity=site_identity)
            active_state = exclusive_file(site_dir, nginx.ACTIVE_STATE.name,
                nginx.active_state_body(http=self.plan["http_port"], https=self.plan["https_port"],
                                        site_body=body),
                uid=0, gid=0, mode=0o644, directory_identity=site_identity)
            self.update(nginx_active={"site": active_site, "state": active_state})
        elif self.read().get("nginx_active") is None:
            raise tx.RecoveryRequired("unowned nginx active site")
        nginx.publish_site(nginx.NGINX_DIR, ROOT, nginx.render_stub())
        if not nginx.config_valid(command("/usr/sbin/nginx", "-t")):
            return False
        self.update(nginx_activation="STARTING")
        action = "reload" if state["nginx_existed"] else "start"
        self.checked("/usr/bin/systemctl", action, "nginx", timeout=120)
        self.update(nginx_activation="ACTIVE")
        return self.checked("/usr/bin/systemctl", "is-active", "nginx") == "active"

    def compensate_nginx(self):
        state = self.read()
        site_receipt = (ROOT / ".install-nginx.json").exists()
        if site_receipt:
            nginx.remove_site(nginx.NGINX_DIR, ROOT)
        elif exists(nginx.NGINX_DIR / nginx.SITE):
            return False
        owned = state.get("nginx_active") or {}
        for key, path in (("site", nginx.ACTIVE_SITE), ("state", nginx.ACTIVE_STATE)):
            if exists(path):
                if key not in owned or not same_identity(path, owned[key]):
                    return False
                path.unlink()
                tx.sync_dir(path.parent)
        if state["nginx_existed"]:
            if not site_receipt:
                return True
            return (nginx.config_valid(command("/usr/sbin/nginx", "-t"))
                    and command("/usr/bin/systemctl", "reload", "nginx").returncode == 0)
        if state.get("nginx_activation"):
            self.checked("/usr/bin/systemctl", "stop", "nginx")
        if state.get("default_site") in ("REMOVING", "REMOVED") and not exists(NGINX_DEFAULT):
            NGINX_DEFAULT.symlink_to(NGINX_DEFAULT_TARGET)
            tx.sync_dir(NGINX_DEFAULT.parent)
        elif state.get("default_site"):
            if not NGINX_DEFAULT.is_symlink() or os.readlink(NGINX_DEFAULT) != NGINX_DEFAULT_TARGET:
                return False
        return nginx.config_valid(command("/usr/sbin/nginx", "-t"))

    def health(self):
        values = database.read_config(self.release, self.config)
        if not nginx.verify_https(port=nginx.live_https_port(self.plan), server_name=self.plan["server_name"],
            cert=ROOT / ".install-tls.crt", password=values.get("GDC_SEED_ADMIN_PASSWORD", "admin")):
            return False
        self.update(health_verified=True)
        return True

    def lifecycle_resource_projection(self, state, *, transition=None, rollback_evidence=None):
        """Derive effective release and configuration from immutable lifecycle evidence."""
        active_release = self.release
        if rollback_evidence is not None:
            if transition is not None:
                raise tx.RecoveryRequired("conflicting active resource evidence")
            state={**state,"config_identity":rollback_evidence["configuration"]["identity"],
                   "config_sha256":rollback_evidence["configuration"]["sha256"],
                   "unit_repair":{"files":rollback_evidence["units"]}}
        if transition is not None:
            upgrade.verify_transition_packages(ROOT,transition)
            active_release = ROOT/"releases"/transition["candidate"]["version"]
            if (not same_identity(active_release,transition["candidate_identity"])
                    or prepare.sealed_tree_digest(active_release)!=transition["candidate_tree_sha256"]):
                raise tx.RecoveryRequired("upgrade release evidence changed")
            rows = [r for r in transition["execution"]["files"] if r["key"]=="configuration"]
            if len(rows)>1 or (rows and rows[0]["status"]!="PUBLISHED"):
                raise tx.RecoveryRequired("upgrade configuration evidence incomplete")
            if rows:
                row=rows[0]
                if row["before"]!={"identity":state["config_identity"],"sha256":state["config_sha256"]}:
                    raise tx.RecoveryRequired("upgrade configuration lineage differs")
                state={**state,"config_identity":row["after_identity"],"config_sha256":row["after_sha256"]}
            if state["config_sha256"]!=transition["configuration"]["after_sha256"]:
                raise tx.RecoveryRequired("upgrade configuration digest differs")
        return active_release, state

    def _maintenance_unit_projection(self,release,state,row,*,unit_digests=None):
        repair=row.get("execution",{}).get("maintenance",{}).get("unit_repair")
        if repair is None:
            return state
        expected=services.expected_file_digests(release,dedicated=self.dedicated) if unit_digests is None else unit_digests
        baseline={(r["kind"],r["name"]):r for r in tx.read_json(ROOT/".install-units.json")["files"]}
        replacements={(r["kind"],r["name"]):r for r in state.get("unit_repair",{}).get("files",[])}
        baseline.update(replacements)
        seen=set()
        for item in repair["files"]:
            after=item["after"]
            key=after["kind"],after["name"]
            if (key in seen or key not in expected or item["before"]!=baseline.get(key)
                    or after["sha256"]!=expected[key]
                    or after["status"] not in ("PUBLISHING","PUBLISHED")
                    or (repair["status"]=="VERIFIED" and after["status"]!="PUBLISHED")
                    or (after["status"]=="PUBLISHED" and
                        (type(after.get("device")) is not int or after["device"]<0
                         or type(after.get("inode")) is not int or after["inode"]<=0))):
                raise tx.RecoveryRequired("maintenance unit lineage differs")
            seen.add(key)
            replacements[key]=after
        return {**state,"unit_repair":{"files":list(replacements.values())}}

    def _historical_unit_digests(self, release, expected_identity, tree_sha256, *, retention_pending=False):
        """Read live seal, or exact retired-history proof; never execute an archive."""
        if exists(release):
            if not same_identity(release, expected_identity) or prepare.sealed_tree_digest(release)!=tree_sha256:
                raise tx.RecoveryRequired("historical committed release seal differs")
            return services.expected_file_digests(release,dedicated=self.dedicated)
        original=_committed_install_record_locked(ROOT,STATE,allow_upgrade=True,allow_retention=retention_pending)
        chain=upgrade.read_chain(ROOT,original)
        retired=upgrade.retired_releases(original,chain,allow_pending=retention_pending).get(release.name)
        if retired is None or retired["identity"]!=expected_identity or retired["tree_sha256"]!=tree_sha256:
            raise tx.RecoveryRequired("missing release without verified retirement")
        paths=services.expected_file_paths(dedicated=self.dedicated)
        digests=read_archived_release_seal(ROOT,tree_sha256,required_files=paths.values())
        return {key:digests[path] for key,path in paths.items()}

    def _original_unit_digests(self, *, retention_pending=False):
        state=self.read()
        return self._historical_unit_digests(self.release,state["release_identity"],state["release_tree_sha256"],retention_pending=retention_pending)

    def history_resource_projection(self,state,history,*,pending_transition=None,recovery_pending=False,retention_pending=False):
        """Fold terminal receipts from original ownership to effective resources.

        Only journaled retired history may use archived seal records.
        The projected endpoint must always remain a live sealed release.
        """
        # A verified retirement promises absence, not merely an archived
        # hash. Reject reappearing version paths and leftover quarantine.
        for row in history:
            retired=row.get("execution",{}).get("maintenance",{}).get("retention")
            if retired is not None and retired["status"]=="VERIFIED":
                for item in retired["releases"]:
                    parent=ROOT/"releases"
                    if exists(parent/item["version"]) or exists(parent/(".retired-"+item["version"]+"-"+item["tree_sha256"])):
                        raise tx.RecoveryRequired("verified retired release reappeared")
        release=self.release
        unit_digests=self._historical_unit_digests(release,state["release_identity"],state["release_tree_sha256"],retention_pending=retention_pending)
        if pending_transition is not None:
            rollback=pending_transition["operation"]=="rollback"
            phases=("UPDATING_UNITS","SWITCHING","RESTORING","RESTORED","ACTIVATING","VERIFYING","COMMITTING") if rollback else (
                "UPDATING_UNITS","SWITCHING","MIGRATING","ACTIVATING","VERIFYING","COMMITTING")
            status_ok=(pending_transition["status"]=="RUNNING" or
                pending_transition["status"]=="RECOVERY_REQUIRED" and (
                    rollback and pending_transition["phase"] in ("ACTIVATING","VERIFYING","COMMITTING")
                    or upgrade.upgrade_reconciliation_eligible(pending_transition)))
            if recovery_pending:
                status_ok=(not rollback and pending_transition["status"] in ("RUNNING","RECOVERY_REQUIRED")
                    and pending_transition["execution"].get("migration_possible") is True
                    and not pending_transition["execution"].get("rollback_resources")
                    and not pending_transition["execution"].get("rollback_verified")
                    and not pending_transition["execution"].get("active"))
                phases=("MIGRATING","MIGRATED","ACTIVATING","VERIFYING","COMMITTING")
            if not status_ok or pending_transition["phase"] not in phases:
                raise tx.RecoveryRequired("unexpected pending candidate projection")
            history=(*history,pending_transition)
        for i,row in enumerate(history):
            if row["phase"] in ("STAGING","STAGED"):
                if i!=len(history)-1:
                    raise tx.RecoveryRequired("nonterminal history predecessor")
                break
            if row["source"]["version"]!=release.name:
                raise tx.RecoveryRequired("resource history source differs")
            if row["status"]=="ROLLED_BACK":
                effects=row["execution"]
                if not upgrade.verified_upgrade_reversal(row):
                    raise tx.RecoveryRequired("rollback database effects require reconciliation")
                evidence=effects.get("rollback_resources")
                if not isinstance(evidence,dict):
                    raise tx.RecoveryRequired("rollback resource evidence missing")
                if row["execution"].get("package_transition"):
                    upgrade.verify_transition_packages(ROOT,row)
                self._verify_rollback_projection(row,evidence,state=state)
                state={**state,"config_identity":evidence["configuration"]["identity"],
                    "config_sha256":evidence["configuration"]["sha256"],"unit_repair":{"files":evidence["units"]}}
                state=self._maintenance_unit_projection(release,state,row,unit_digests=unit_digests)
                continue
            if row["status"]!="COMMITTED" and row is not pending_transition:
                raise tx.RecoveryRequired("nonterminal resource history")
            candidate=ROOT/"releases"/row["candidate"]["version"]
            candidate_digests=self._historical_unit_digests(candidate,row["candidate_identity"],row["candidate_tree_sha256"],retention_pending=retention_pending)
            if row["configuration"]["before_sha256"]!=state["config_sha256"]:
                raise tx.RecoveryRequired("historical configuration source differs")
            plan=upgrade.unit_digest_transition(unit_digests,candidate_digests)
            if plan!=row["units"]:
                raise tx.RecoveryRequired("historical unit plan differs")
            upgrade.verify_transition_packages(ROOT,row)
            baseline={(r["kind"],r["name"]):r for r in tx.read_json(ROOT/".install-units.json")["files"]}
            replacements={(r["kind"],r["name"]):r for r in state.get("unit_repair",{}).get("files",[])}
            baseline.update(replacements)
            expected={"unit:"+r["kind"]+":"+r["name"]:r for r in plan}
            if row["configuration"]["before_sha256"]!=row["configuration"]["after_sha256"]:
                expected["configuration"]=row["configuration"]
            files=row["execution"]["files"]
            observed={r["key"]:r for r in files}
            if len(observed)!=len(files) or observed.keys()!=expected.keys():
                raise tx.RecoveryRequired("historical file inventory differs")
            for key,item in observed.items():
                change=expected[key]
                if (item["status"]!="PUBLISHED" or item["before"]["sha256"]!=change["before_sha256"]
                        or item["after_sha256"]!=change["after_sha256"]):
                    raise tx.RecoveryRequired("historical file digest differs")
                if key=="configuration":
                    if item["parent_identity"]!=identity(self.config.parent):
                        raise tx.RecoveryRequired("historical configuration parent differs")
                    if item["before"]["identity"]!=state["config_identity"]:
                        raise tx.RecoveryRequired("historical configuration inode differs")
                    state={**state,"config_identity":item["after_identity"],"config_sha256":item["after_sha256"]}
                else:
                    pair=change["kind"],change["name"]
                    path={"unit":services.SYSTEMD,"tmpfiles":services.TMPFILES_DIR}[pair[0]]/pair[1]
                    if item["parent_identity"]!=identity(tx.protected_dir(path.parent)):
                        raise tx.RecoveryRequired("historical unit parent differs")
                    prior=baseline.get(pair)
                    before=item["before"]["identity"]
                    if (prior is None or prior["status"]!="PUBLISHED"
                            or (prior["device"],prior["inode"],prior["sha256"])!=
                            (before["device"],before["inode"],item["before"]["sha256"])):
                        raise tx.RecoveryRequired("historical unit inode differs")
                    after=item["after_identity"]
                    replacements[pair]={"kind":pair[0],"name":pair[1],"status":"PUBLISHED",
                        "device":after["device"],"inode":after["inode"],"sha256":item["after_sha256"]}
            if state["config_sha256"]!=row["configuration"]["after_sha256"]:
                raise tx.RecoveryRequired("historical configuration projection differs")
            state={**state,"unit_repair":{"files":list(replacements.values())}}
            release=candidate
            unit_digests=candidate_digests
            state=self._maintenance_unit_projection(release,state,row,unit_digests=unit_digests)
        if not exists(release):
            raise tx.RecoveryRequired("projected active or rollback release is retired or missing")
        return release,state

    def collect_install_evidence(self, *, allow_missing_current=False, allow_missing_units=False,
                                 allow_inactive_runtime=False, maintenance=False, transition=None,
                                 rollback_evidence=None, history=(), recovery_pending=False, retention_pending=False):
        """Check concrete receipts at the commit boundary; no new effects."""
        state = self.read()
        if (state.get("migration_verified") is not True or state.get("health_verified") is not True
                or state.get("nginx_activation") != "ACTIVE"):
            raise tx.RecoveryRequired("migration, HTTPS or health evidence missing")
        if not self.owned_directories_confirmed(state):
            raise tx.RecoveryRequired("installed directory/account evidence missing")
        if state.get("release_status") != "PREPARED":
            raise tx.RecoveryRequired("candidate release identity changed")
        if not history:
            if not same_identity(self.release,state["release_identity"]):
                raise tx.RecoveryRequired("candidate release identity changed")
            if prepare.sealed_tree_digest(self.release)!=state.get("release_tree_sha256"):
                raise tx.RecoveryRequired("sealed release contents changed")
        if recovery_pending and (not maintenance or transition is None or rollback_evidence is not None):
            raise tx.RecoveryRequired("recovery resource admission requires stopped candidate")
        if history:
            pending=transition if transition is not None and (recovery_pending or transition["status"]=="RUNNING" or
                transition["status"]=="RECOVERY_REQUIRED" and (transition["operation"]=="rollback"
                    or upgrade.upgrade_reconciliation_eligible(transition))) else None
            active_release,state=self.history_resource_projection(state,history,pending_transition=pending,
                **({"recovery_pending":True} if recovery_pending else {}),
                **({"retention_pending":True} if retention_pending else {}))
            if rollback_evidence is not None:
                state={**state,"config_identity":rollback_evidence["configuration"]["identity"],
                    "config_sha256":rollback_evidence["configuration"]["sha256"],
                    "unit_repair":{"files":rollback_evidence["units"]}}
        else:
            active_release, state = self.lifecycle_resource_projection(
                state, transition=transition, rollback_evidence=rollback_evidence)
        current = tx.current_target(ROOT)
        expected_current = "releases/"+active_release.name
        if current != expected_current and not (allow_missing_current and current is None):
            raise tx.RecoveryRequired("active release changed")
        if (not same_identity(self.config, state["config_identity"])
                or packages.digest(self.config) != state["config_sha256"]):
            raise tx.RecoveryRequired("installed configuration changed")
        if self.dedicated:
            if (state.get("cluster") != "BOOTSTRAPPED"
                    or not same_identity(PGDATA, state["pgdata_identity"])
                    or not same_identity(PGCONF, state["pgconf_identity"])):
                raise tx.RecoveryRequired("dedicated cluster identity changed")
            rows = self.cluster_state()
            if (len(rows) != 1 or int(rows[0]["port"]) != self.plan["pg_port"]
                    or rows[0].get("pgdata") != str(PGDATA) or rows[0].get("running") is not True):
                raise tx.RecoveryRequired("dedicated cluster not active")
        elif state.get("external_admitted") is not True:
            raise tx.RecoveryRequired("external admission evidence missing")
        replacements = state.get("unit_repair", {}).get("files", [])
        if history:
            unit_files,_=services.inspect_published_files(active_release,ROOT,dedicated=self.dedicated,
                replacements=replacements,historical_digests=self._original_unit_digests(retention_pending=retention_pending),allow_missing=allow_missing_units)
        elif transition is None:
            unit_files, _ = services.inspect_published_files(
                self.release, ROOT, dedicated=self.dedicated, replacements=replacements,
                allow_missing=allow_missing_units)
        else:
            unit_files=services.verify_upgrade_files(self.release,active_release,ROOT,
                dedicated=self.dedicated,replacements=replacements,
                transitions=transition["execution"]["files"])
        if maintenance:
            self.units.maintenance_snapshot()
        elif allow_inactive_runtime:
            self.units.runtime_repair_candidates()
        else:
            unit_states = {name: self.units.state(name) for name in services.UNITS}
            if (unit_states[services.TARGET].get("UnitFileState") != "enabled"
                    or any(unit_states[name].get("ActiveState") != "active"
                           for name in (services.TARGET, services.API, services.SCHEDULER))
                    or unit_states[services.MIGRATE].get("ActiveState") != "inactive"):
                raise tx.RecoveryRequired("runtime activation evidence changed")
        package_receipt = tx.read_json(ROOT / ".install-packages.json")
        if (package_receipt.get("schema_version") != 2 or package_receipt.get("status") != "APPLIED"
                or not packages.same_actions(package_receipt["actions"], self.plan["packages"])
                or (package_receipt["effect_started"] and
                    not all(package_receipt.get(k) is True for k in
                            ("lock_verified", "guards_restored", "host_marks_verified")))):
            raise tx.RecoveryRequired("package application evidence missing")
        site = nginx.NGINX_DIR / nginx.SITE
        site_receipt = tx.read_json(ROOT / ".install-nginx.json")
        info, digest = services.checked_file(site)
        if (site_receipt.get("schema_version") != 1
                or (info.st_dev, info.st_ino) != (site_receipt.get("device"), site_receipt.get("inode"))
                or digest != site_receipt.get("sha256")):
            raise tx.RecoveryRequired("nginx site evidence changed")
        tls = {STATE / "tls/server.crt": "tls_server_crt", STATE / "tls/server.key": "tls_server_key",
               ROOT / ".install-tls.crt": "tls_trust"}
        if transition is None and rollback_evidence is None and not history:
            self.backup_config_snapshot()
        else:
            self.backup_config_snapshot(evidence=state)
        row = state.get("tls_trust", {})
        if (not same_identity(ROOT / ".install-tls.crt", row.get("identity"))
                or packages.digest(ROOT / ".install-tls.crt") != row.get("sha256")):
            raise tx.RecoveryRequired("TLS trust evidence changed")
        return sorted({str(self.config), str(site), str(ROOT / "current"), str(active_release),
                       str(STATE / "install-state.json"), *map(str, tls), *unit_files})

    def install_state(self,*,last_operation="install"):
        files = self.collect_install_evidence()
        state = self.read()
        record = {"schema_version": 2, "status": "INSTALL_VERIFIED", "version": self.doc["version"],
                  "artifact_sha256": self.doc["artifact_sha256"], "mode": self.plan["mode"],
                  "plan_sha256": plan_digest(self.plan),
                  "ports": {k: self.plan[k] for k in ("http_port", "https_port", "pg_port", "api_port")},
                  "server_name": self.plan["server_name"], "packages": self.plan["packages"],
                  "cluster_created": self.dedicated, "nginx_default_removed": state.get("default_site") == "REMOVED",
                  "files": files, "directories": sorted(state["directories"]),
                  "last_operation": last_operation, "result": "success"}
        if self.initial_runtime_profile():
            preparation = state["runtime_preparation"]
            validate_mcp_initial_preparation(preparation, self.doc, self.plan,
                release=self.release, tree=prepare.sealed_tree_digest(self.release),
                payload_digest=verified_payload_digest(self.payload))
            record.update(initial_api_profile="base",
                **self.initial_runtime_profile(),
                runtime_preparation_sha256=projection_digest(preparation))
        if not self.write_install_state(record):
            return False
        # Bind the exact projection to the protected host receipt before
        # the transaction can become COMMITTED.
        self.update(final_state="VERIFIED", projection_sha256=projection_digest(record),
                    resource_receipts=resource_receipt_digests(ROOT))
        return True

    def write_install_state(self, record):
        state_identity = self.verify_directory(STATE)
        state = self.read()
        path = STATE / "install-state.json"
        if not same_identity(path, state["state_file"]):
            raise tx.RecoveryRequired("install-state identity changed")
        # Pin existing state inode, never follow a substituted path or truncate
        # another resource; the durable transaction remains authoritative.
        directory_fd = os.open(STATE, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory_fd)
            if (info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != tuple(
                    state_identity[k] for k in ("device", "inode", "uid", "gid", "mode")):
                raise tx.RecoveryRequired("install-state directory changed")
            fd = os.open("install-state.json", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
        with os.fdopen(fd, "r+b") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    (info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != tuple(
                    state["state_file"][k] for k in ("device", "inode", "uid", "gid", "mode"))):
                raise tx.RecoveryRequired("install-state inode changed")
            body = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()
            if len(body) > 65536:
                raise tx.RecoveryRequired("install-state projection too large")
            stream.truncate(0)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if stream.read(len(body) + 1) != body:
                raise tx.RecoveryRequired("install-state write not confirmed")
        return same_identity(path, state["state_file"])

    def compensate_install_state(self):
        self.update(final_state="RECOVERY_REQUIRED")
        return self.write_install_state({"schema_version": 1, "status": "RECOVERY_REQUIRED",
                                         "version": self.doc["version"],
                                         "artifact_sha256": self.doc["artifact_sha256"]})

    def steps(self):
        return [
            tx.Step("packages", self.apply_packages, self.compensate_packages),
            tx.Step("directories", self.directories, self.compensate_directories),
            tx.Step("release", self.prepare_release, self.compensate_release),
            tx.Step("configuration", self.configuration, self.compensate_configuration),
            tx.Step("database", self.database, self.compensate_database),
            tx.Step("units", self.units.stage, self.units.unstage),
            tx.Step("migration", self.migrate, self.compensate_migration),
            tx.Step("activation", self.units.activate, self.units.deactivate),
            tx.Step("nginx", self.initial_nginx, self.compensate_nginx),
            tx.Step("health", self.health, lambda: True),
            tx.Step("install-state", self.install_state, self.compensate_install_state),
        ]

    def execute(self):
        # This internal entrypoint is not called by the public CLI until the
        # actual disposable-host install and recovery gate has passed.
        self.begin()
        return tx.execute(ROOT, version=self.doc["version"], digest=self.doc["artifact_sha256"],
            mode=self.plan["mode"], plan_digest=plan_digest(self.plan), steps=self.steps())


    def recover(self):
        """Internal explicit recovery of the original verified install only.

        The caller supplies the same authenticated bundle and immutable plan
        as execute. No fresh admission, account creation or apply replay.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        def admit():
            receipt = self.read()
            return (receipt.get("schema_version") == 1
                    and receipt.get("version") == self.doc["version"]
                    and receipt.get("artifact_sha256") == self.doc["artifact_sha256"]
                    and receipt.get("plan_sha256") == plan_digest(self.plan))
        return tx.recover(ROOT, version=self.doc["version"], digest=self.doc["artifact_sha256"],
            mode=self.plan["mode"], plan_digest=plan_digest(self.plan), steps=self.steps(), admit=admit)


    def reinstall_admission(self, *, candidate_payload=None, candidate_doc=None, candidate_workspace=None):
        """Internal same-version no-op admission. No implicit repair effects.

        Original authenticated bundle and plan are required. The caller must
        not treat a historical projection alone as live readiness.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            if exists(root / upgrade.RECEIPT):
                try:
                    record,transition,reversal,history=self._active_lifecycle_locked(root)
                    if transition is not None or reversal is not None or history:
                        inputs=self._active_bundle_inputs(root,record,transition,reversal,history=history,
                            candidate_payload=candidate_payload,candidate_doc=candidate_doc,
                            candidate_workspace=candidate_workspace)
                        self._verify_effective_release(record,transition,reversal,*inputs,history=history)
                        return {"status":"ALREADY_INSTALLED","changed":False}
                except (OSError,ValueError,RuntimeError,KeyError,TypeError):
                    return {"status":"RECOVERY_REQUIRED","reason":"active release admission failed","changed":False}
            if any(v is not None for v in (candidate_payload,candidate_doc,candidate_workspace)):
                return {"status":"RECOVERY_REQUIRED","reason":"unexpected candidate inputs","changed":False}
            record = _committed_install_record_locked(root, STATE)
            if record["version"] != self.doc["version"]:
                return {"status": "UPGRADE_REQUIRED", "changed": False}
            if (record["artifact_sha256"] != self.doc["artifact_sha256"]
                    or record["plan_sha256"] != plan_digest(self.plan)
                    or record["mode"] != self.plan["mode"]):
                return {"status": "RECOVERY_REQUIRED", "reason": "original install identity differs",
                        "changed": False}
            failure = self.live_install_failure()
            if failure is not None:
                return {"status": "RECOVERY_REQUIRED", "reason": failure, "changed": False}
            return {"status": "ALREADY_INSTALLED", "changed": False}


    def live_install_failure(self, *, allow_missing_current=False, allow_missing_units=False,
                             allow_inactive_runtime=False, include_health=True):
        def resources():
            options = {}
            if allow_missing_current:
                options["allow_missing_current"] = True
            if allow_missing_units:
                options["allow_missing_units"] = True
            if allow_inactive_runtime:
                options["allow_inactive_runtime"] = True
            return self.collect_install_evidence(**options)
        checks = [
            ("installed resources", resources),
            ("package closure", lambda: not packages.planner.plan(
                self.payload / "debs", self.workspace, mode=self.plan["mode"])["install_actions"]),
            ("database revision", lambda: database.migration_check(
                self.release, self.config, fresh=False)["db_revision_is_head"]),
        ]
        if include_health:
            checks.append(("HTTPS health", self.reinstall_health))
        for name, check in checks:
            try:
                if not check():
                    return name
            except Exception:
                # Only bounded structural diagnostics, never DB/command output.
                return name
        return None

    def reinstall_health(self):
        http_only = nginx.live_http_only_port()
        if http_only is not None:
            return nginx.verify_http_only(port=http_only)
        return nginx.verify_https(port=nginx.live_https_port(self.plan), server_name=self.plan["server_name"],
                                  cert=ROOT / ".install-tls.crt", password=None,
                                  pins=loopback_pins(self.read()))

    def _effective_maintenance_required(self,root):
        if not exists(root/upgrade.RECEIPT):
            return False
        row=tx.read_json(root/upgrade.RECEIPT)
        # Preserve first-install repair compatibility while the first candidate
        # is only staged; all later or effectful transitions need active admission.
        return row.get("previous_sha256") is not None or row.get("phase") not in ("STAGING","STAGED")

    def _maintenance_context(self,root,kind,*,active_payload,active_doc,active_workspace,allow_pending=True):
        options={"allow_upgrade":True}
        if allow_pending:
            options["allow_"+kind]=True
        original=_committed_install_record_locked(root,STATE,**options)
        if any(original[k]!=v for k,v in (("version",self.doc["version"]),
                ("artifact_sha256",self.doc["artifact_sha256"]),("plan_sha256",plan_digest(self.plan)),
                ("mode",self.plan["mode"]))):
            raise tx.RecoveryRequired("maintenance original identity differs")
        chain=upgrade.read_chain(root,original)
        if not chain or chain[-1]["status"] not in ("COMMITTED","ROLLED_BACK"):
            raise tx.RecoveryRequired("maintenance requires terminal active upgrade")
        latest=chain[-1]
        entries=upgrade.maintenance_records(latest,allow_pending=(kind,) if allow_pending else ())
        active=next((r for r in reversed(chain) if r["status"]=="COMMITTED"),None)
        record={**original,**upgrade.maintenance_binding(latest)}
        inputs=self._active_bundle_inputs(root,record,active,None,history=tuple(chain),
            candidate_payload=active_payload,candidate_doc=active_doc,candidate_workspace=active_workspace)
        source=original
        for row in chain[:-1]:
            source=upgrade.terminal_source(source,row)
        if len(chain)>1:
            source={**source,"history_origin":original}
        return dict(root=root,source=source,latest=latest,history=tuple(chain),record=record,
            binding=upgrade.maintenance_binding(latest),entries=entries,active=active,inputs=inputs)

    def _maintenance_mark(self,context,kind,item):
        latest=context["latest"]
        root=context["root"]
        if upgrade.read(root,context["source"])!=latest:
            raise tx.RecoveryRequired("maintenance lifecycle receipt changed")
        if any(k in item and item[k]!=v for k,v in context["binding"].items()):
            raise tx.RecoveryRequired("maintenance effect binding changed")
        entries={**context["entries"],kind:{**item,**context["binding"]}}
        row={**latest,"execution":{**latest["execution"],"maintenance":entries}}
        upgrade.write(root,context["source"],row)
        context.update(latest=row,entries=entries,history=(*context["history"][:-1],row))

    def _maintenance_resources(self,context,*,check_revision=True,include_health=True,**options):
        root=context["root"]
        if upgrade.read(root,context["source"])!=context["latest"]:
            raise tx.RecoveryRequired("maintenance lifecycle receipt changed")
        self.collect_install_evidence(history=context["history"],**options)
        release,state=self.history_resource_projection(self.read(),context["history"],
            **({"retention_pending":True} if options.get("retention_pending") else {}))
        payload,workspace,revision=context["inputs"]
        active=context["active"]
        if active is not None:
            if verified_payload_digest(payload)!=active.get("candidate_payload_sha256"):
                raise tx.RecoveryRequired("maintenance active payload differs")
        else:
            prepare.verifier.verify_inventory(payload)
        if packages.planner.plan(payload/"debs",workspace,mode=context["record"]["mode"])["install_actions"]:
            raise tx.RecoveryRequired("maintenance package closure differs")
        if not self.dedicated and database.read_config(release,self.config)["DATABASE_URL"]!=self.database_url:
            raise tx.RecoveryRequired("maintenance database endpoint differs")
        if check_revision and database.migration_check(release,self.config,fresh=False)["repo_heads"]!=[revision]:
            raise tx.RecoveryRequired("maintenance revision differs")
        if include_health and self.reinstall_health() is not True:
            raise tx.RecoveryRequired("maintenance HTTPS health differs")
        return release,state

    def _repair_effective_current(self,root,**inputs):
        ctx=self._maintenance_context(root,"current_repair",**inputs)
        target="releases/"+ctx["record"]["version"]
        previous=ctx["entries"].get("current_repair")
        current=tx.current_target(root)
        if current not in (None,target):
            raise tx.RecoveryRequired("different current release")
        self._maintenance_resources(ctx,allow_missing_current=current is None,include_health=current is not None)
        pending=previous is not None and previous["status"]!="VERIFIED"
        if current==target:
            if pending:
                tx.sync_dir(root)
                self._maintenance_resources(ctx)
                self._maintenance_mark(ctx,"current_repair",dict(target=target,status="VERIFIED"))
                return {"status":"REPAIRED","changed":False,"reconciled":True}
            return {"status":"ALREADY_INSTALLED","changed":False}
        self._maintenance_mark(ctx,"current_repair",dict(target=target,status="PUBLISHING"))
        changed=False
        try:
            self._maintenance_resources(ctx,allow_missing_current=True,include_health=False)
            if not tx.switch_current(root,expected=None,target=target):
                raise tx.RecoveryRequired("current publication not confirmed")
            changed=True
            self._maintenance_resources(ctx)
            self._maintenance_mark(ctx,"current_repair",dict(target=target,status="VERIFIED"))
            return {"status":"REPAIRED","changed":True}
        except Exception:
            self._maintenance_mark(ctx,"current_repair",dict(target=target,status="RECOVERY_REQUIRED"))
            return {"status":"RECOVERY_REQUIRED","changed":changed,"effect_possible":True}

    def _repair_effective_runtime(self,root,**inputs):
        ctx=self._maintenance_context(root,"runtime_repair",**inputs)
        self._maintenance_resources(ctx,allow_inactive_runtime=True,include_health=False)
        candidates=self.units.runtime_repair_candidates()
        previous=ctx["entries"].get("runtime_repair")
        if not candidates and (previous is None or previous["status"]=="VERIFIED"):
            self._maintenance_resources(ctx)
            return {"status":"ALREADY_INSTALLED","changed":False}
        self._maintenance_mark(ctx,"runtime_repair",dict(status="STARTING",unit=None))
        started=[]
        try:
            for unit in candidates:
                self._maintenance_resources(ctx,allow_inactive_runtime=True,include_health=False)
                if unit not in self.units.runtime_repair_candidates():
                    continue
                self._maintenance_mark(ctx,"runtime_repair",dict(status="STARTING",unit=unit))
                if self.units.start_repair_unit(unit) is not True:
                    raise tx.RecoveryRequired("runtime start not confirmed")
                started.append(unit)
            if self.units.runtime_repair_candidates():
                raise tx.RecoveryRequired("runtime repair incomplete")
            self._maintenance_resources(ctx)
            self._maintenance_mark(ctx,"runtime_repair",dict(status="VERIFIED",unit=None))
            return {"status":"REPAIRED","changed":bool(started),"units_started":started}
        except Exception:
            self._maintenance_mark(ctx,"runtime_repair",dict(status="RECOVERY_REQUIRED",unit=ctx["entries"]["runtime_repair"]["unit"]))
            return {"status":"RECOVERY_REQUIRED","changed":True if started else None,"effect_possible":True}

    def _repair_effective_units(self,root,**inputs):
        ctx=self._maintenance_context(root,"unit_repair",**inputs)
        release,state=self._maintenance_resources(ctx,allow_missing_units=True)
        rows=[dict(r) for r in state.get("unit_repair",{}).get("files",[])]
        _,missing=services.inspect_published_files(release,root,dedicated=self.dedicated,
            replacements=rows,allow_missing=True,historical_digests=self._original_unit_digests())
        previous=ctx["entries"].get("unit_repair")
        if not missing and (previous is None or previous["status"]=="VERIFIED"):
            return {"status":"ALREADY_INSTALLED","changed":False}
        # Bind repair effects to the pre-maintenance projection of this
        # exact terminal transition, not to historical installed file bytes.
        latest=ctx["latest"]
        without={**latest,"execution":{**latest["execution"],"maintenance":{
            k:v for k,v in ctx["entries"].items() if k!="unit_repair"}}}
        _,prior=self.history_resource_projection(self.read(),(*ctx["history"][:-1],without))
        baseline={(r["kind"],r["name"]):r for r in tx.read_json(root/".install-units.json")["files"]}
        baseline.update({(r["kind"],r["name"]):r for r in prior.get("unit_repair",{}).get("files",[])})
        repair_state={"unit_repair":{"status":"PUBLISHING","files":rows}}
        def persist(status="PUBLISHING"):
            entries=[]
            for r in rows:
                key=r["kind"],r["name"]
                if r!=baseline[key]:
                    entries.append({"before":baseline[key],"after":dict(r)})
            self._maintenance_mark(ctx,"unit_repair",dict(status=status,files=entries))
        persist()
        count=0
        try:
            count=services.repair_missing_files(release,root,None,repair_state,
                dedicated=self.dedicated,historical_digests=self._original_unit_digests(),persist=persist)
            self._maintenance_resources(ctx)
            persist("VERIFIED")
            return {"status":"REPAIRED","changed":bool(count),"files_restored":count}
        except Exception:
            # Only durable publication evidence can authorize reconciliation.
            self._maintenance_mark(ctx,"unit_repair",dict(status="RECOVERY_REQUIRED",
                files=ctx["entries"]["unit_repair"]["files"]))
            return {"status":"RECOVERY_REQUIRED","changed":True if count else None,"effect_possible":True}

    def repair_current(self,*,active_payload=None,active_doc=None,active_workspace=None):
        """Explicit bounded repair of an absent current pointer.

        No fresh install, service restart, secret replacement, or database
        change. A failed postcheck retains the new pointer and durable
        intent for reconciliation; never deletes a possibly in-use release.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            if self._effective_maintenance_required(root):
                return self._repair_effective_current(root,active_payload=active_payload,
                    active_doc=active_doc,active_workspace=active_workspace)
            if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                raise tx.RecoveryRequired("unexpected maintenance active bundle")
            record = _committed_install_record_locked(root, STATE, allow_current_repair=True)
            if record["version"] != self.doc["version"]:
                return {"status": "UPGRADE_REQUIRED", "changed": False}
            if (record["artifact_sha256"] != self.doc["artifact_sha256"]
                    or record["plan_sha256"] != plan_digest(self.plan)
                    or record["mode"] != self.plan["mode"]):
                return {"status": "RECOVERY_REQUIRED", "reason": "original install identity differs",
                        "changed": False}
            target = "releases/" + record["version"]
            if self.units.target != target:
                raise tx.RecoveryRequired("repair target identity differs")
            binding = {"version": record["version"], "artifact_sha256": record["artifact_sha256"],
                       "plan_sha256": record["plan_sha256"], "target": target}
            previous = self.read().get("current_repair")
            if previous is not None and (any(previous.get(k) != v for k, v in binding.items())
                    or previous.get("status") not in ("PUBLISHING", "RECOVERY_REQUIRED", "VERIFIED")):
                raise tx.RecoveryRequired("current repair receipt identity mismatch")
            try:
                current = tx.current_target(root)
            except tx.RecoveryRequired:
                return {"status": "RECOVERY_REQUIRED", "reason": "unknown current pointer",
                        "changed": False}
            if current not in (None, target):
                return {"status": "RECOVERY_REQUIRED", "reason": "different current release",
                        "changed": False}
            pending = previous is not None and previous["status"] != "VERIFIED"
            failure = self.live_install_failure(allow_missing_current=current is None,
                                                include_health=current is not None)
            if failure is not None:
                return {"status": "RECOVERY_REQUIRED", "reason": failure, "changed": False}
            if current == target:
                if pending:
                    tx.sync_dir(root)
                    if tx.current_target(root) != target:
                        raise tx.RecoveryRequired("current changed during reconciliation")
                    self.update(current_repair={**binding, "status": "VERIFIED"})
                    return {"status": "REPAIRED", "changed": False, "reconciled": True}
                return {"status": "ALREADY_INSTALLED", "changed": False}
            # Record intent before atomic no-replace publication.
            self.update(current_repair={**binding, "status": "PUBLISHING"})
            changed = False
            try:
                if not tx.switch_current(root, expected=None, target=target):
                    raise tx.RecoveryRequired("current publication not confirmed")
                changed = True
                if not self.reinstall_health() or tx.current_target(root) != target:
                    raise tx.RecoveryRequired("HTTPS health or current not confirmed")
                self.update(current_repair={**binding, "status": "VERIFIED"})
            except Exception:
                self.update(current_repair={**binding, "status": "RECOVERY_REQUIRED"})
                return {"status": "RECOVERY_REQUIRED", "reason": "current repair postcondition",
                        "changed": changed, "effect_possible": True}
            return {"status": "REPAIRED", "changed": True}


    def repair_unit_files(self,*,active_payload=None,active_doc=None,active_workspace=None):
        """Restore missing committed unit files while runtime is active.

        No daemon reload, service start, reset, or database effect. The
        original receipt remains digest-bound; replacement identity is
        recorded in the protected host receipt. Explicit reconciliation
        verifies interrupted publication before returning success.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            if self._effective_maintenance_required(root):
                return self._repair_effective_units(root,active_payload=active_payload,
                    active_doc=active_doc,active_workspace=active_workspace)
            if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                raise tx.RecoveryRequired("unexpected maintenance active bundle")
            record = _committed_install_record_locked(root, STATE, allow_unit_repair=True)
            if record["version"] != self.doc["version"]:
                return {"status": "UPGRADE_REQUIRED", "changed": False}
            if (record["artifact_sha256"] != self.doc["artifact_sha256"]
                    or record["plan_sha256"] != plan_digest(self.plan)
                    or record["mode"] != self.plan["mode"]):
                return {"status": "RECOVERY_REQUIRED", "reason": "original install identity differs",
                        "changed": False}
            failure = self.live_install_failure(allow_missing_units=True)
            if failure is not None:
                return {"status": "RECOVERY_REQUIRED", "reason": failure, "changed": False}
            state = self.read()
            previous = state.get("unit_repair")
            rows = previous["files"] if previous else []
            _, missing = services.inspect_published_files(
                self.release, root, dedicated=self.dedicated, replacements=rows, allow_missing=True)
            pending = previous is not None and previous["status"] != "VERIFIED"
            if not missing and not pending:
                return {"status": "ALREADY_INSTALLED", "changed": False}
            binding = {k: record[k] for k in ("version", "artifact_sha256", "plan_sha256")}
            state["unit_repair"] = {**binding, "status": "PUBLISHING", "files": rows}
            self.save(state)
            count = 0
            try:
                count = services.repair_missing_files(
                    self.release, root, self.receipt, state, dedicated=self.dedicated)
                if self.live_install_failure() is not None:
                    raise tx.RecoveryRequired("unit repair postconditions not confirmed")
                state = self.read()
                state["unit_repair"]["status"] = "VERIFIED"
                self.save(state)
            except Exception:
                # Read back the durable receipt instead of overwriting a
                # newly published inode with stale pre-effect evidence.
                state = self.read()
                state["unit_repair"]["status"] = "RECOVERY_REQUIRED"
                self.save(state)
                return {"status": "RECOVERY_REQUIRED", "reason": "unit repair postcondition",
                        "changed": True if count else None, "effect_possible": True}
            return {"status": "REPAIRED", "changed": bool(count), "files_restored": count}


    def repair_runtime(self,*,active_payload=None,active_doc=None,active_workspace=None):
        """Explicitly start cleanly inactive API/scheduler, never restart.

        A stopped target, failed unit, pending job, changed loaded unit,
        or unknown resource is not automatically repaired. No daemon
        reload, enable, migration, or DB administration.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            if self._effective_maintenance_required(root):
                return self._repair_effective_runtime(root,active_payload=active_payload,
                    active_doc=active_doc,active_workspace=active_workspace)
            if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                raise tx.RecoveryRequired("unexpected maintenance active bundle")
            record = _committed_install_record_locked(root, STATE, allow_runtime_repair=True)
            if record["version"] != self.doc["version"]:
                return {"status": "UPGRADE_REQUIRED", "changed": False}
            if (record["artifact_sha256"] != self.doc["artifact_sha256"]
                    or record["plan_sha256"] != plan_digest(self.plan)
                    or record["mode"] != self.plan["mode"]):
                return {"status": "RECOVERY_REQUIRED", "reason": "original install identity differs",
                        "changed": False}
            failure = self.live_install_failure(allow_inactive_runtime=True, include_health=False)
            if failure is not None:
                return {"status": "RECOVERY_REQUIRED", "reason": failure, "changed": False}
            candidates = self.units.runtime_repair_candidates()
            previous = self.read().get("runtime_repair")
            pending = previous is not None and previous["status"] != "VERIFIED"
            if not candidates and not pending:
                failure = self.live_install_failure()
                return ({"status": "RECOVERY_REQUIRED", "reason": failure, "changed": False} if failure
                        else {"status": "ALREADY_INSTALLED", "changed": False})
            binding = {k: record[k] for k in ("version", "artifact_sha256", "plan_sha256")}
            started = []
            self.update(runtime_repair={**binding, "status": "STARTING", "unit": None})
            try:
                for unit in candidates:
                    # Recheck the full resource admission and loaded state
                    # before each effect. An already active unit is skipped.
                    if self.live_install_failure(allow_inactive_runtime=True, include_health=False):
                        raise tx.RecoveryRequired("runtime repair admission changed")
                    if unit not in self.units.runtime_repair_candidates():
                        continue
                    self.update(runtime_repair={**binding, "status": "STARTING", "unit": unit})
                    if self.units.start_repair_unit(unit) is not True:
                        raise tx.RecoveryRequired("runtime start not confirmed")
                    started.append(unit)
                if self.units.runtime_repair_candidates() or self.live_install_failure() is not None:
                    raise tx.RecoveryRequired("runtime repair health not confirmed")
                self.update(runtime_repair={**binding, "status": "VERIFIED", "unit": None})
            except Exception:
                receipt = self.read()["runtime_repair"]
                self.update(runtime_repair={**receipt, "status": "RECOVERY_REQUIRED"})
                return {"status": "RECOVERY_REQUIRED", "reason": "runtime repair postcondition",
                        "changed": True if started else None, "effect_possible": True}
            return {"status": "REPAIRED", "changed": bool(started), "units_started": started}


    def backup_config_snapshot(self, *, evidence=None):
        """Capture only exact admitted configuration/TLS bytes."""
        state = live_tls_state(self.read() if evidence is None else evidence)
        paths = ((self.config, state["config_identity"], state["config_sha256"]),
                 (STATE / "tls/server.crt", state["tls_server_crt"]["identity"], state["tls_server_crt"]["sha256"]),
                 (STATE / "tls/server.key", state["tls_server_key"]["identity"], state["tls_server_key"]["sha256"]))
        result = {}
        for path, expected, digest in paths:
            parent = self.verify_directory(path.parent)
            directory = os.open(path.parent,os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                info = os.fstat(directory)
                actual = dict(device=info.st_dev,inode=info.st_ino,uid=info.st_uid,
                              gid=info.st_gid,mode=stat.S_IMODE(info.st_mode))
                if actual != parent:
                    raise tx.RecoveryRequired("backup configuration directory changed")
                fd = os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
                with os.fdopen(fd,"rb") as stream:
                    info = os.fstat(stream.fileno())
                    actual = dict(device=info.st_dev,inode=info.st_ino,uid=info.st_uid,
                                  gid=info.st_gid,mode=stat.S_IMODE(info.st_mode))
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or actual != expected:
                        raise tx.RecoveryRequired("backup configuration identity changed")
                    body = stream.read(1048577)
                if not same_identity(path.parent,parent) or not same_identity(path,expected):
                    raise tx.RecoveryRequired("backup configuration path changed")
            finally:
                os.close(directory)
            if not 0 < len(body) <= 1048576 or hashlib.sha256(body).hexdigest() != digest:
                raise tx.RecoveryRequired("backup configuration digest changed")
            result[str(path).lstrip("/")] = body
        return result

    def backup_installed(self, *, with_config=False, candidate_payload=None,
                         candidate_doc=None, candidate_workspace=None):
        """Internal online backup of a verified committed installation.

        Holds lifecycle lock across source admission and receipt publication.
        Upgrade/restore orchestration will use the same backup primitive
        after explicit service quiescence; no service changes here.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            if exists(root / upgrade.RECEIPT):
                effective, transition, reversal, history = self._active_lifecycle_locked(root)
                if transition is not None or reversal is not None or history:
                    return self._backup_active_upgrade_locked(root,effective,transition,reversal,
                        with_config=with_config,candidate_payload=candidate_payload,
                        candidate_doc=candidate_doc,candidate_workspace=candidate_workspace,history=history)
            if any(v is not None for v in (candidate_payload,candidate_doc,candidate_workspace)):
                raise tx.RecoveryRequired("unexpected active candidate inputs")
            record = _committed_install_record_locked(root, STATE)
            if any(record[k] != v for k, v in (
                    ("version", self.doc["version"]), ("artifact_sha256", self.doc["artifact_sha256"]),
                    ("plan_sha256", plan_digest(self.plan)), ("mode", self.plan["mode"]))):
                raise tx.RecoveryRequired("backup source identity differs")
            if self.live_install_failure() is not None:
                raise tx.RecoveryRequired("backup source admission failed")
            directory = self.verify_directory(STATE / "backups")
            values = database.read_config(self.release, self.config)
            revision = database.migration_check(self.release, self.config, fresh=False)["repo_heads"][0]
            config = self.backup_config_snapshot() if with_config else None
            def revalidate():
                return (self.live_install_failure() is None
                        and database.read_config(self.release, self.config)["DATABASE_URL"] == values["DATABASE_URL"]
                        and database.migration_check(self.release, self.config, fresh=False)["repo_heads"] == [revision]
                        and (not with_config or self.backup_config_snapshot() == config))
            return backup.create_backup(self.release, STATE / "backups", url=values["DATABASE_URL"],
                version=record["version"], artifact_sha256=record["artifact_sha256"],
                mode=record["mode"], revision=revision, expected_directory=directory,
                config_files=config, revalidate=revalidate)


    def _active_bundle_inputs(self,root,record,transition,reversal,*,candidate_payload,
                              candidate_doc,candidate_workspace,history=()):
        """Resolve authenticated payload inputs for a terminal transition."""
        if transition is not None:
            if (transition.get("operation")=="rollback" and transition["candidate"]==
                    upgrade.release_identity(self.doc["version"],self.doc["artifact_sha256"])):
                if any(v is not None for v in (candidate_payload,candidate_doc,candidate_workspace)):
                    raise tx.RecoveryRequired("unexpected original rollback bundle")
                return self.payload,self.workspace,transition["candidate_head"]
            if (candidate_payload is None or candidate_doc is None or candidate_workspace is None
                    or upgrade.release_identity(candidate_doc["version"],candidate_doc["artifact_sha256"])
                        != transition["candidate"]):
                raise tx.RecoveryRequired("authenticated active candidate inputs required")
            payload, workspace = candidate_payload, candidate_workspace
            revision = transition["candidate_head"]
        else:
            if any(v is not None for v in (candidate_payload,candidate_doc,candidate_workspace)):
                raise tx.RecoveryRequired("unexpected candidate inputs for verified reversal")
            payload, workspace = self.payload, self.workspace
            revision = (next(row["source_revision"] for row in reversed(history) if row["status"]=="ROLLED_BACK")
                        if history else upgrade.read(root,record)["source_revision"])
        return payload,workspace,revision

    def _verify_effective_release(self,record,transition,reversal,payload,workspace,revision,*,history=()):
        """Shared read-only active release admission for backup and reinstall."""
        options={"history":history} if history else {}
        self.collect_install_evidence(transition=transition,rollback_evidence=reversal,**options)
        if transition is not None:
            if (not transition.get("candidate_payload_sha256")
                    or verified_payload_digest(payload)!=transition["candidate_payload_sha256"]):
                raise tx.RecoveryRequired("active candidate payload inventory differs or unbound")
        else:
            tx.protected_dir(payload)
            prepare.verifier.verify_inventory(payload)
        if packages.planner.plan(payload/"debs",workspace,mode=record["mode"])["install_actions"]:
            raise tx.RecoveryRequired("active package closure differs")
        release,effective=(self.history_resource_projection(self.read(),history) if history else
            self.lifecycle_resource_projection(self.read(),transition=transition,rollback_evidence=reversal))
        if (database.migration_check(release,self.config,fresh=False)["repo_heads"]!=[revision]
                or self.reinstall_health() is not True):
            raise tx.RecoveryRequired("active database revision or HTTPS differs")
        return release,effective

    def _backup_active_upgrade_locked(self, root, record, transition, reversal, *,
                                      with_config, candidate_payload, candidate_doc, candidate_workspace, history=()):
        """Reuse the online backup engine under the existing lifecycle lock.

        Candidate inputs follow the existing internal authenticated-bundle
        caller contract. No public CLI or restore authority is granted here.
        """
        payload,workspace,revision=self._active_bundle_inputs(root,record,transition,reversal,
            candidate_payload=candidate_payload,candidate_doc=candidate_doc,candidate_workspace=candidate_workspace,history=history)
        rollback_receipt=upgrade.read(root,record) if reversal is not None else None
        def checked():
            if reversal is not None and upgrade.read(root,record)!=rollback_receipt:
                raise tx.RecoveryRequired("rollback receipt changed during backup")
            if self._active_lifecycle_locked(root)!=(record,transition,reversal,history):
                raise tx.RecoveryRequired("active lifecycle changed during backup")
            release,effective=self._verify_effective_release(
                record,transition,reversal,payload,workspace,revision,history=history)
            values=database.read_config(release,self.config)
            config=self.backup_config_snapshot(evidence=effective) if with_config else None
            return release,values["DATABASE_URL"],config
        release,url,config=checked()
        def revalidate():
            return checked()==(release,url,config)
        directory=self.verify_directory(STATE/"backups")
        return backup.create_backup(release,STATE/"backups",url=url,
            version=record["version"],artifact_sha256=record["artifact_sha256"],
            mode=record["mode"],revision=revision,expected_directory=directory,
            config_files=config,revalidate=revalidate)

    def plan_rollback(self,*,receipt_name=None,active_payload=None,active_doc=None,active_workspace=None,
                      target_payload=None,target_doc=None,target_workspace=None,external_dba=False):
        """Read-only, receipt-bound rollback plan for a settled active release.

        Both bundles, retained source history and exact archive are admitted.
        No database, unit, pointer or journal effects are performed. The
        plan is a preview; execution must re-admit it under the lifecycle
        lock and require explicit operator authorization.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            plan,_=self._plan_rollback_locked(root,receipt_name=receipt_name,
                active_payload=active_payload,active_doc=active_doc,active_workspace=active_workspace,
                target_payload=target_payload,target_doc=target_doc,target_workspace=target_workspace,
                external_dba=external_dba)
            return plan

    def _rollback_target_bundle(self,selected,prior,*,target_payload,target_doc,target_workspace):
        original=upgrade.release_identity(self.doc["version"],self.doc["artifact_sha256"])
        if selected["source"]==original:
            if any(v is not None for v in (target_payload,target_doc,target_workspace)):
                raise tx.RecoveryRequired("unexpected original rollback target bundle")
            return self.payload,self.workspace,verified_payload_digest(self.payload)
        active=next((r for r in reversed(prior) if r["status"]=="COMMITTED"),None)
        if (active is None or target_payload is None or target_doc is None or target_workspace is None
                or upgrade.release_identity(target_doc["version"],target_doc["artifact_sha256"])!=selected["source"]
                or active["candidate"]!=selected["source"]):
            raise tx.RecoveryRequired("authenticated rollback target bundle required")
        target_digest=verified_payload_digest(target_payload)
        if target_digest!=active.get("candidate_payload_sha256"):
            raise tx.RecoveryRequired("rollback target inventory differs")
        return target_payload,target_workspace,target_digest

    def _plan_rollback_locked(self,root,*,receipt_name,active_payload,active_doc,active_workspace,
                              target_payload,target_doc,target_workspace,external_dba=False):
        if type(external_dba) is not bool or external_dba and self.dedicated:
            raise ValueError("external DBA handoff requires external mode")
        ctx=self._maintenance_context(root,"restore",active_payload=active_payload,
            active_doc=active_doc,active_workspace=active_workspace,allow_pending=False)
        release,state=self._maintenance_resources(ctx)
        chain=ctx["history"]
        index,selected=upgrade.rollback_selection(chain,receipt_name)
        prior=chain[:index]
        target,target_state=self.history_resource_projection(self.read(),prior)
        if target.name!=selected["source"]["version"] or target_state["config_sha256"]!=selected["configuration"]["before_sha256"]:
            raise tx.RecoveryRequired("rollback target resource lineage differs")
        package_payload,package_workspace,target_digest=self._rollback_target_bundle(selected,prior,
            target_payload=target_payload,target_doc=target_doc,target_workspace=target_workspace)
        if packages.planner.plan(package_payload/"debs",package_workspace,mode=ctx["record"]["mode"])["install_actions"]:
            raise tx.RecoveryRequired("rollback target package closure differs")
        folder=STATE/"backups"
        directory_identity=self.verify_directory(folder)
        with backup.private_directory(folder,directory_identity) as directory:
            receipt,files=upgrade.verified_rollback_archive(directory,selected)
        before=files["etc/datarelay-control/datarelay-control.env"]
        active_snapshot=self.backup_config_snapshot(evidence=state)
        for name,path in (("var/lib/datarelay-control/tls/server.crt",STATE/"tls/server.crt"),
                          ("var/lib/datarelay-control/tls/server.key",STATE/"tls/server.key")):
            # Rollback keeps the live certificate, so one regenerated after
            # the archived upgrade is not a lineage difference.
            if files[name]!=active_snapshot[str(path).lstrip("/")] and live_tls_state(state) is state:
                raise tx.RecoveryRequired("rollback TLS evidence differs")
        old=database.bootstrap_module(target).parse_native_env(before.decode())
        current=database.read_config(release,self.config)
        for key in ("DATABASE_URL","ENCRYPTION_KEY","GDC_PROTECTION_HASH_SALT"):
            if not current.get(key) or old.get(key)!=current[key]:
                raise tx.RecoveryRequired("rollback database or encryption identity differs")
        tx.protected_dir(package_workspace)
        with tempfile.TemporaryDirectory(prefix=".rollback-env-",dir=package_workspace) as scratch:
            config=Path(scratch)/database.ENV_NAME
            fd=os.open(config,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,"wb") as stream:
                stream.write(before)
            if database.compatible_revision(target,config,receipt["revision"])!=selected["source_revision"]:
                raise tx.RecoveryRequired("rollback target graph head differs")
        self._maintenance_resources(ctx)
        source_payload,source_workspace,_=ctx["inputs"]
        source_digest=verified_payload_digest(source_payload)
        if ctx["active"] is not None and source_digest!=ctx["active"].get("candidate_payload_sha256"):
            raise tx.RecoveryRequired("rollback source payload differs")
        if self.backup_config_snapshot(evidence=state)!=active_snapshot or verified_payload_digest(package_payload)!=target_digest:
            raise tx.RecoveryRequired("rollback inputs changed during admission")
        with backup.private_directory(folder,directory_identity) as directory:
            if upgrade.verified_rollback_archive(directory,selected)!=(receipt,files):
                raise tx.RecoveryRequired("rollback archive changed during admission")
        result={"schema_version":1,"operation":"rollback_plan","status":"PLANNED",
            "current_history_sha256":upgrade.digest(chain[-1]),
            "selected_transition_sha256":upgrade.digest(selected),
            "preparation_sha256":selected["preparation_sha256"],
            "source":upgrade.release_identity(ctx["record"]["version"],ctx["record"]["artifact_sha256"]),
            "target":selected["source"],"mode":ctx["record"]["mode"],
            "plan_sha256":ctx["record"]["plan_sha256"],
            "source_revision":ctx["inputs"][2],"target_revision":receipt["revision"],
            "source_payload_sha256":source_digest,
            "backup_directory_identity":directory_identity,
            "target_payload_sha256":target_digest,
            "target_identity":identity(target),
            "target_tree_sha256":prepare.sealed_tree_digest(target),
            "backup_receipt":selected["execution"]["backup_receipt"],
            "archive":receipt["backup"],
            "configuration":{"before_sha256":state["config_sha256"],"after_sha256":target_state["config_sha256"]},
            "units":upgrade.unit_transition(release,target,dedicated=self.dedicated),
            "requires_confirmation":"ROLLBACK","requires_exclusive_writers":True,
            "external_empty_target_required":not self.dedicated}
        if self.dedicated:
            observed=database.dedicated_restore_identity(**self.dedicated_restore_endpoint(current["DATABASE_URL"]))
            result["database_identity"]={k:v for k,v in observed.items() if k!="sessions"}
        elif external_dba:
            result["external_dba_handoff"]=True
            result["database_identity"]=backup.external_rollback_identity(current["DATABASE_URL"])
        plan={**result,"rollback_plan_sha256":upgrade.digest(result)}
        return plan,dict(source_closure=(source_payload,source_workspace,source_digest),target_inputs=(package_payload,package_workspace,target_digest),
            source=release,state=state,target=target,selected=selected,files=files,snapshot=active_snapshot,
            directory_identity=directory_identity,url=current["DATABASE_URL"],history=chain)

    def _rollback_archives(self,execution,selected,*,expected_directory=None,require_safety=True):
        folder=STATE/"backups"
        directory_identity=self.verify_directory(folder)
        plan=execution.row["rollback_plan"]
        if (directory_identity!=plan["backup_directory_identity"]
                or expected_directory is not None and expected_directory!=directory_identity):
            raise tx.RecoveryRequired("rollback archive directory changed")
        with backup.private_directory(folder,directory_identity) as directory:
            receipt,files=upgrade.verified_rollback_archive(directory,selected)
            if receipt["backup"]!=plan["archive"]:
                raise tx.RecoveryRequired("rollback source archive changed")
            if require_safety:
                binding=execution.row["execution"]["backup_receipt"]
                safety=binding["archive"]
                name=safety["dump"]["name"]
                if (backup.verify_backup(directory,name,mode=plan["mode"])!=safety
                        or backup.fingerprint(directory,name+".native.json")["sha256"]!=binding["receipt_sha256"]):
                    raise tx.RecoveryRequired("rollback safety archive changed")
                cfg=safety["config"]
                safety_files=backup.read_config_tar(directory,cfg["name"],cfg)
                if (hashlib.sha256(safety_files["etc/datarelay-control/datarelay-control.env"]).hexdigest()!=
                        plan["configuration"]["before_sha256"]
                        or any(files[k]!=safety_files[k] for k in files if k!="etc/datarelay-control/datarelay-control.env")):
                    raise tx.RecoveryRequired("rollback safety configuration differs")
        return receipt,files

    def _rollback_check(self,e,ctx,*,candidate=False,stopped=False,require_safety=True,
                        full_resources=True,after_database=False):
        if (e.root!=ROOT or e.row["operation"]!="rollback" or upgrade.read(ROOT,e.record)!=e.row):
            raise tx.RecoveryRequired("rollback execution identity differs")
        source,state,history=self._execution_source(e)
        plan=e.row["rollback_plan"]
        target=ctx["target"]
        if (source!=ctx["source"] or tuple(history)!=tuple(ctx["history"])
                or not same_identity(target,e.row["candidate_identity"])
                or prepare.sealed_tree_digest(target)!=e.row["candidate_tree_sha256"]):
            raise tx.RecoveryRequired("rollback release history changed")
        for payload,workspace,digest in (ctx["source_closure"],ctx["target_inputs"]):
            if (verified_payload_digest(payload)!=digest
                    or packages.planner.plan(payload/"debs",workspace,mode=plan["mode"])["install_actions"]):
                raise tx.RecoveryRequired("rollback package closure changed")
        _,files=self._rollback_archives(e,ctx["selected"],expected_directory=ctx["directory_identity"],
                                        require_safety=require_safety)
        if files!=ctx["files"]:
            raise tx.RecoveryRequired("rollback source configuration changed")
        release=target if candidate else source
        if full_resources:
            if e.row["status"]=="COMMITTED":
                self.collect_install_evidence(history=(*history,e.row),maintenance=stopped)
            else:
                self.collect_install_evidence(history=history,transition=e.row if candidate else None,maintenance=stopped)
        if stopped and (not self.units.maintenance_stopped() or backup.require_no_other_sessions(ctx["url"]) is not True):
            raise tx.RecoveryRequired("rollback writers not quiescent")
        if self.dedicated:
            observed=database.dedicated_restore_identity(**ctx["endpoint"])
            expected=e.row["execution"].get("database_after") if after_database else plan["database_identity"]
            if (not isinstance(expected,dict) or any(observed.get(k)!=v for k,v in expected.items() if k!="sessions")
                    or stopped and observed["sessions"]!=0):
                raise tx.RecoveryRequired("rollback database identity changed")
        else:
            if not plan.get("external_dba_handoff") or ctx["url"]!=self.database_url:
                raise tx.RecoveryRequired("external rollback endpoint differs")
            observed=backup.external_rollback_identity(ctx["url"])
            if observed!=plan["database_identity"]:
                raise tx.RecoveryRequired("external rollback database identity changed")
        if full_resources:
            if database.read_config(release,self.config)["DATABASE_URL"]!=ctx["url"]:
                raise tx.RecoveryRequired("rollback database URL changed")
        return state,observed

    def _rollback_verify(self,e,ctx):
        self._rollback_check(e,ctx,candidate=True,after_database=True)
        row=e.row
        if (database.migration_check(ctx["target"],self.config,fresh=False)["repo_heads"]!=[row["candidate_head"]]
                or self.reinstall_health() is not True):
            raise tx.RecoveryRequired("rollback target revision or HTTPS differs")
        return {"source":row["source"],"candidate":row["candidate"],"head":row["candidate_head"],
            "tree_sha256":row["candidate_tree_sha256"],"configuration_sha256":row["configuration"]["after_sha256"],
            "plan_sha256":row["plan_sha256"],"backup_receipt":row["execution"]["backup_receipt"],"verified":True}

    def execute_rollback(self,*,expected_plan_sha256,confirm,writers_quiesced=False,receipt_name=None,
                         active_payload=None,active_doc=None,active_workspace=None,
                         target_payload=None,target_doc=None,target_workspace=None):
        """Internal explicit rollback. Never invoke against live data without separate authorization."""
        if confirm!="ROLLBACK" or writers_quiesced is not True:
            raise ValueError("ROLLBACK confirmation and exclusive writers required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            plan,ctx=self._plan_rollback_locked(root,receipt_name=receipt_name,
                active_payload=active_payload,active_doc=active_doc,active_workspace=active_workspace,
                target_payload=target_payload,target_doc=target_doc,target_workspace=target_workspace)
            if plan["rollback_plan_sha256"]!=expected_plan_sha256:
                raise tx.RecoveryRequired("rollback approved plan changed")
            if not self.dedicated:
                # Healthy-source planning cannot also prove an externally
                # emptied target. Never silently drop or empty external data.
                raise tx.RecoveryRequired("external rollback requires explicit DBA recovery workflow")
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            ctx["endpoint"]=self.dedicated_restore_endpoint(ctx["url"])
            return upgrade.run_rollback(root,original,plan,expected_plan=plan,confirm=confirm,
                writers_quiesced=writers_quiesced,**self._rollback_callbacks(root,plan,ctx))

    def _rollback_callbacks(self,root,plan,ctx):
        def quiesce(e):
            self._rollback_check(e,ctx,require_safety=False)
            if (database.migration_check(ctx["source"],self.config,fresh=False)["repo_heads"]!=[plan["source_revision"]]
                    or self.reinstall_health() is not True):
                raise tx.RecoveryRequired("rollback source health changed")
            return self.units.quiesce_for_restore()
        def capture(e):
            _,before=self._rollback_check(e,ctx,stopped=True,require_safety=False)
            def unchanged():
                _,now=self._rollback_check(e,ctx,stopped=True,require_safety=False)
                if (now!=before or self.backup_config_snapshot(evidence=ctx["state"])!=ctx["snapshot"]
                        or database.migration_check(ctx["source"],self.config,fresh=False)["repo_heads"]!=[plan["source_revision"]]):
                    raise tx.RecoveryRequired("rollback safety backup source changed")
                return True
            unchanged()
            folder=STATE/"backups"
            archived=backup.create_backup(ctx["source"],folder,url=ctx["url"],
                version=plan["source"]["version"],artifact_sha256=plan["source"]["artifact_sha256"],
                mode=plan["mode"],revision=plan["source_revision"],expected_directory=ctx["directory_identity"],
                config_files=ctx["snapshot"],revalidate=unchanged)
            unchanged()
            with backup.private_directory(folder,ctx["directory_identity"]) as directory:
                name=archived["dump"]["name"]
                if backup.verify_backup(directory,name,mode=plan["mode"])!=archived:
                    raise tx.RecoveryRequired("rollback safety backup differs")
                cfg=archived["config"]
                verified=backup.read_config_tar(directory,cfg["name"],cfg)
                if any(verified[k]!=ctx["snapshot"][str(path).lstrip("/")] for k,path in (
                        ("etc/datarelay-control/datarelay-control.env",self.config),
                        ("var/lib/datarelay-control/tls/server.crt",STATE/"tls/server.crt"),
                        ("var/lib/datarelay-control/tls/server.key",STATE/"tls/server.key"))):
                    raise tx.RecoveryRequired("rollback safety backup configuration differs")
                return {"archive":archived,"receipt_sha256":backup.fingerprint(directory,name+".native.json")["sha256"],
                        "database_before":before}
        def configure(e):
            state,_=self._rollback_check(e,ctx,stopped=True)
            body=ctx["files"]["etc/datarelay-control/datarelay-control.env"]
            if plan["configuration"]["before_sha256"]!=plan["configuration"]["after_sha256"]:
                upgrade.replace_owned_file(self.config,parent_identity=self.verify_directory(ETC),
                    before={"identity":state["config_identity"],"sha256":state["config_sha256"]},
                    after=body,record=lambda r:e.record_file({"key":"configuration",**r}),limit=65536)
            return True
        def update_units(e):
            state,_=self._rollback_check(e,ctx,stopped=True,full_resources=False)
            return services.apply_upgrade_files(ctx["source"],ctx["target"],root,dedicated=self.dedicated,
                replacements=state.get("unit_repair",{}).get("files",[]),expected_changes=plan["units"],
                record=e.record_file,historical_digests=self._original_unit_digests())
        def switch(e):
            self._rollback_check(e,ctx,stopped=True,full_resources=False)
            self._verify_linked_candidate_units(e,ctx["history"])
            _,target_state=self.history_resource_projection(self.read(),ctx["history"],pending_transition=e.row)
            snapshot=self.backup_config_snapshot(evidence=target_state)
            if snapshot[str(self.config).lstrip("/")]!=ctx["files"]["etc/datarelay-control/datarelay-control.env"]:
                raise tx.RecoveryRequired("rollback target configuration changed before switch")
            if plan["units"] and self.units.reload_upgrade_units() is not True:
                return False
            return tx.switch_current(root,expected="releases/"+ctx["source"].name,target="releases/"+ctx["target"].name)
        def restore(e):
            _,before=self._rollback_check(e,ctx,candidate=True,stopped=True)
            if before!=e.row["execution"]["backup_receipt"]["database_before"]:
                raise tx.RecoveryRequired("rollback pre-restore database changed")
            # The existing dedicated restore adapter enforces the exact local
            # database and non-FORCE semantics. The ordered engine already
            # persisted RESTORING before this explicitly confirmed boundary.
            if self.dedicated:
                after=database.recreate_dedicated_database(**ctx["endpoint"],expected=before,confirm="RESTORE")
                e.save(database_after=after)
            else:
                backup.require_empty_target(backup.connection_env(ctx["url"]))
                self._rollback_check(e,ctx,candidate=True,stopped=True)
            self._rollback_check(e,ctx,candidate=True,stopped=True,after_database=True)
            with backup.private_directory(STATE/"backups",ctx["directory_identity"]) as directory:
                restored=backup.restore_empty_archive(directory,plan["archive"]["dump"]["name"],
                    url=ctx["url"],mode=plan["mode"],expected_receipt=plan["archive"],confirm="RESTORE")
                if restored!=plan["archive"]:
                    raise tx.RecoveryRequired("rollback restore receipt differs")
            self._rollback_check(e,ctx,candidate=True,stopped=True,after_database=True)
            if database.migration_check(ctx["target"],self.config,fresh=False)["repo_heads"]!=[plan["target_revision"]]:
                raise tx.RecoveryRequired("rollback restored revision differs")
            return {"archive":restored["dump"],"revision":plan["target_revision"]}
        def activate(e):
            self._rollback_check(e,ctx,candidate=True,stopped=True,after_database=True)
            if database.migration_check(ctx["target"],self.config,fresh=False)["repo_heads"]!=[plan["target_revision"]]:
                raise tx.RecoveryRequired("rollback activation revision differs")
            return self.units.resume_after_restore()
        return dict(quiesce=quiesce,capture=capture,configure=configure,update_units=update_units,
            switch=switch,restore=restore,activate=activate,verify=lambda e:self._rollback_verify(e,ctx),
            commit_verify=lambda e:self._rollback_verify(e,ctx))

    def prepare_external_rollback(self,*,expected_plan_sha256,confirm,writers_quiesced=False,receipt_name=None,
                                  active_payload=None,active_doc=None,active_workspace=None,
                                  target_payload=None,target_doc=None,target_workspace=None):
        """Quiesce and capture a durable safety backup; stop for the DBA."""
        if self.dedicated or confirm!="ROLLBACK" or writers_quiesced is not True:
            raise ValueError("external ROLLBACK confirmation and exclusive writers required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            plan,ctx=self._plan_rollback_locked(root,receipt_name=receipt_name,
                active_payload=active_payload,active_doc=active_doc,active_workspace=active_workspace,
                target_payload=target_payload,target_doc=target_doc,target_workspace=target_workspace,
                external_dba=True)
            if plan["rollback_plan_sha256"]!=expected_plan_sha256:
                raise tx.RecoveryRequired("external rollback approved plan changed")
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            return upgrade.run_rollback(root,original,plan,expected_plan=plan,confirm=confirm,
                writers_quiesced=writers_quiesced,**self._rollback_callbacks(root,plan,ctx))

    def resume_external_rollback(self,*,expected_receipt_sha256,confirm,writers_quiesced=False,
                                 active_payload=None,active_doc=None,active_workspace=None,
                                 target_payload=None,target_doc=None,target_workspace=None):
        """Resume after DBA-owned emptying, only at the exact backup boundary."""
        if self.dedicated or confirm!="ROLLBACK" or writers_quiesced is not True:
            raise ValueError("external ROLLBACK confirmation and exclusive writers required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            chain=upgrade.read_chain(root,original)
            if not chain:
                raise tx.RecoveryRequired("external rollback handoff missing")
            row=chain[-1]
            if (row["operation"]!="rollback" or row["status"]!="RUNNING" or row["phase"]!="BACKED_UP"
                    or not row["rollback_plan"].get("external_dba_handoff")
                    or upgrade.digest(row)!=expected_receipt_sha256):
                raise tx.RecoveryRequired("external rollback handoff changed")
            ctx=self._rollback_resume_context(root,original,chain,active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace,target_payload=target_payload,
                target_doc=target_doc,target_workspace=target_workspace,source_current=True)
            source=original
            for prior in chain[:-1]:
                source=upgrade.terminal_source(source,prior)
            e=upgrade.RollbackExecution(root,{**source,"history_origin":original},row)
            self._rollback_check(e,ctx,stopped=True)
            backup.require_empty_target(backup.connection_env(ctx["url"]))
            self._rollback_check(e,ctx,stopped=True)
            admission={"handoff_sha256":upgrade.digest(row["execution"]["external_handoff"]),
                       "database_identity":row["rollback_plan"]["database_identity"]}
            callbacks=self._rollback_callbacks(root,row["rollback_plan"],ctx)
            del callbacks["quiesce"],callbacks["capture"]
            return upgrade.continue_rollback(e,external_empty_verified=admission,**callbacks)

    def reconcile_rollback(self,*,confirm,expected_plan_sha256,active_payload=None,active_doc=None,
                           active_workspace=None,target_payload=None,target_doc=None,target_workspace=None):
        """Re-admit only completed restore postconditions; never replay database effects."""
        if confirm!="ROLLBACK":
            raise ValueError("explicit ROLLBACK confirmation required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            chain=upgrade.read_chain(root,original)
            if not chain or chain[-1]["operation"]!="rollback":
                raise tx.RecoveryRequired("rollback reconciliation required")
            row=chain[-1]
            plan=row["rollback_plan"]
            if (not self.dedicated and not plan.get("external_dba_handoff")
                    or plan["rollback_plan_sha256"]!=expected_plan_sha256 or
                    row["phase"] not in ("ACTIVATING","VERIFYING","COMMITTING","COMPLETE")):
                raise tx.RecoveryRequired("rollback needs explicit operator recovery")
            ctx=self._rollback_resume_context(root,original,chain,active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace,target_payload=target_payload,
                target_doc=target_doc,target_workspace=target_workspace)
            return upgrade.reconcile_rollback(root,original,confirm=confirm,expected_plan_sha256=expected_plan_sha256,
                verify=lambda e:self._rollback_verify(e,ctx))

    def _rollback_resume_context(self,root,original,chain,*,active_payload,active_doc,active_workspace,
                                  target_payload,target_doc,target_workspace,source_current=False):
        row=chain[-1]
        plan=row["rollback_plan"]
        history=tuple(chain[:-1])
        index,selected=upgrade.rollback_selection(history,plan["backup_receipt"]["name"])
        source,state=self.history_resource_projection(self.read(),history)
        active=next((r for r in reversed(history) if r["status"]=="COMMITTED"),None)
        source_inputs=self._active_bundle_inputs(root,{**original,**row["source"]},active,None,history=history,
            candidate_payload=active_payload,candidate_doc=active_doc,candidate_workspace=active_workspace)
        payload,workspace,_=source_inputs
        source_digest=verified_payload_digest(payload)
        if (source_digest!=plan["source_payload_sha256"]
                or active is not None and source_digest!=active.get("candidate_payload_sha256")):
            raise tx.RecoveryRequired("rollback source payload differs")
        target,target_state=self.history_resource_projection(self.read(),history[:index])
        target_inputs=self._rollback_target_bundle(selected,history[:index],target_payload=target_payload,
            target_doc=target_doc,target_workspace=target_workspace)
        if target_inputs[2]!=plan["target_payload_sha256"]:
            raise tx.RecoveryRequired("rollback reconciliation target payload differs")
        folder=STATE/"backups"
        directory_identity=self.verify_directory(folder)
        with backup.private_directory(folder,directory_identity) as directory:
            _,files=upgrade.verified_rollback_archive(directory,selected)
        url=database.read_config(source if source_current else target,self.config)["DATABASE_URL"]
        old=database.bootstrap_module(target).parse_native_env(files["etc/datarelay-control/datarelay-control.env"].decode())
        if old.get("DATABASE_URL")!=url:
            raise tx.RecoveryRequired("rollback reconciliation database URL differs")
        return dict(source=source,target=target,state=state,history=history,selected=selected,files=files,
            source_closure=(payload,workspace,source_digest),target_inputs=target_inputs,directory_identity=directory_identity,
            url=url,endpoint=self.dedicated_restore_endpoint(url) if self.dedicated else None)

    def restore_static_admission(self):
        """Verify immutable installed resources without assuming DB head/health."""
        self.collect_install_evidence(maintenance=True)
        if packages.planner.plan(self.payload / "debs", self.workspace,
                                 mode=self.plan["mode"])["install_actions"]:
            raise tx.RecoveryRequired("restore package closure differs")
        if not self.dedicated:
            self.verify_external_config()

    def dedicated_restore_endpoint(self, url):
        from urllib.parse import urlsplit
        parsed = urlsplit(url)
        if (parsed.hostname != "127.0.0.1" or parsed.port != self.plan["pg_port"]
                or parsed.username != database.ROLE or parsed.path != "/" + database.DATABASE
                or parsed.query):
            raise tx.RecoveryRequired("dedicated restore URL differs")
        return dict(socket_dir=Path("/run/postgresql"), data_directory=PGDATA,
                    port=self.plan["pg_port"], administrator="postgres")

    def restore_installed(self, name, *, confirm, writers_quiesced=False,
                          active_payload=None,active_doc=None,active_workspace=None):
        """Internal native restore; explicit operator exclusion is required.

        Never call this on a live target without the specific destructive
        approval. Unknown outcomes stay RECOVERY_REQUIRED; no replay,
        automatic drop retry, credential reset or unverified activation.
        """
        if confirm != "RESTORE" or writers_quiesced is not True:
            raise ValueError("RESTORE confirmation and exclusive writer quiescence required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            linked=self._effective_maintenance_required(root)
            if linked:
                ctx=self._maintenance_context(root,"restore",active_payload=active_payload,
                    active_doc=active_doc,active_workspace=active_workspace,allow_pending=False)
                record=ctx["record"]
                release,state=self._maintenance_resources(ctx,check_revision=False,
                    include_health=False,maintenance=True)
                def static_admission():
                    return self._maintenance_resources(ctx,check_revision=False,
                        include_health=False,maintenance=True)
                def snapshot_config():
                    return self.backup_config_snapshot(evidence=state)
                def live_failure():
                    self._maintenance_resources(ctx)
                    return None
                def save_restore(binding):
                    self._maintenance_mark(ctx,"restore",binding)
            else:
                if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                    raise tx.RecoveryRequired("unexpected maintenance active bundle")
                record = _committed_install_record_locked(root, STATE)
                if any(record[k] != v for k,v in (
                        ("version",self.doc["version"]), ("artifact_sha256",self.doc["artifact_sha256"]),
                        ("plan_sha256",plan_digest(self.plan)), ("mode",self.plan["mode"]))):
                    raise tx.RecoveryRequired("restore installation identity differs")
                release=self.release
                static_admission=self.restore_static_admission
                snapshot_config=self.backup_config_snapshot
                live_failure=self.live_install_failure
                def save_restore(binding):
                    self.update(restore=binding)
                static_admission()
            folder = STATE / "backups"
            directory_identity = self.verify_directory(folder)
            url = database.read_config(release,self.config)["DATABASE_URL"]
            mode = record["mode"]
            snapshot = snapshot_config()
            with backup.private_directory(folder,directory_identity) as directory:
                source = backup.verify_backup(directory,name,mode=mode)
                if source["revision"] is None:
                    raise tx.RecoveryRequired("empty safety backup is not a restore source")
                head = database.compatible_revision(release,self.config,source["revision"])
                if linked and head!=ctx["inputs"][2]:
                    raise tx.RecoveryRequired("restore graph head differs from active release")
                if tuple(map(int,source["version"].split("."))) > tuple(map(int,record["version"].split("."))):
                    raise tx.RecoveryRequired("newer backup version cannot be restored")
                if source["config"] is not None:
                    cfg = backup.read_config_tar(directory,source["config"]["name"],source["config"])
                    old = database.bootstrap_module(release).parse_native_env(
                        cfg["etc/datarelay-control/datarelay-control.env"].decode())
                    current = database.read_config(release,self.config)
                    # Preserve existing configuration; never implicitly replace
                    # secret keys. A different key requires explicit reconciliation.
                    for key in ("ENCRYPTION_KEY","GDC_PROTECTION_HASH_SALT"):
                        if old.get(key) != current.get(key):
                            raise tx.RecoveryRequired("backup encryption configuration differs")
                elif source["artifact_sha256"] != record["artifact_sha256"]:
                    raise tx.RecoveryRequired("cross-version backup requires configuration evidence")
                if self.dedicated:
                    if live_failure() is not None:
                        raise tx.RecoveryRequired("dedicated restore source not healthy")
                    endpoint = self.dedicated_restore_endpoint(url)
                    initial = database.dedicated_restore_identity(**endpoint)
                    revision = database.migration_check(release,self.config,fresh=False)["repo_heads"][0]
                else:
                    # External restore never drops or recreates a DB. It must
                    # already be empty, and the DBA must exclude all writers.
                    backup.require_empty_target(backup.connection_env(url))
                    endpoint, initial, revision = None, None, None
                binding = {k:record[k] for k in ("version","artifact_sha256","plan_sha256")}
                binding.update(source=source, pre_restore=None, database_before=initial,
                               database_after=None, head=head, status="RUNNING", phase="QUIESCING")
                save_restore(binding)
                def mark(phase, **changes):
                    nonlocal binding
                    binding = {**binding, **changes, "phase":phase}
                    save_restore(binding)
                def quiescent():
                    static_admission()
                    if not self.units.maintenance_stopped():
                        raise tx.RecoveryRequired("restore runtime not quiescent")
                    if database.read_config(release,self.config)["DATABASE_URL"] != url:
                        raise tx.RecoveryRequired("restore database configuration changed")
                    if snapshot_config() != snapshot:
                        raise tx.RecoveryRequired("restore config/TLS changed")
                    if backup.require_no_other_sessions(url) is not True:
                        raise tx.RecoveryRequired("restore writers not quiescent")
                    if linked and self.dedicated:
                        expected=binding["database_after"] or binding["database_before"]
                        observed=database.dedicated_restore_identity(**endpoint)
                        if (observed["sessions"]!=0 or any(observed[k]!=expected[k]
                                for k in ("system_identifier","database_oid"))):
                            raise tx.RecoveryRequired("restore database identity changed")
                    return True
                try:
                    if self.units.quiesce_for_restore() is not True or quiescent() is not True:
                        raise tx.RecoveryRequired("runtime quiescence failed")
                    before = database.dedicated_restore_identity(**endpoint) if self.dedicated else None
                    if self.dedicated and (before["database_oid"] != initial["database_oid"]
                            or before["system_identifier"] != initial["system_identifier"] or before["sessions"] != 0):
                        raise tx.RecoveryRequired("dedicated database identity changed")
                    mark("BACKING_UP", database_before=before)
                    def backup_source_unchanged():
                        quiescent()
                        if self.dedicated:
                            if (database.dedicated_restore_identity(**endpoint) != before
                                    or database.migration_check(release,self.config,fresh=False)["repo_heads"] != [revision]):
                                raise tx.RecoveryRequired("pre-restore backup source changed")
                        return True
                    safety = backup.create_backup(release,folder,url=url,
                        version=record["version"],artifact_sha256=record["artifact_sha256"],mode=mode,
                        revision=revision,expected_directory=directory_identity,config_files=snapshot,
                        revalidate=backup_source_unchanged)
                    if backup.verify_backup(directory,safety["dump"]["name"],mode=mode) != safety:
                        raise tx.RecoveryRequired("pre-restore backup verification failed")
                    mark("BACKED_UP",pre_restore=safety)
                    if backup.verify_backup(directory,name,mode=mode) != source or quiescent() is not True:
                        raise tx.RecoveryRequired("restore source or target changed")
                    if self.dedicated:
                        mark("RECREATING")
                        after = database.recreate_dedicated_database(**endpoint,expected=before,confirm=confirm)
                        mark("RECREATED",database_after=after)
                        if quiescent() is not True or database.dedicated_restore_identity(**endpoint) != after:
                            raise tx.RecoveryRequired("recreated database identity changed")
                    mark("RESTORING")
                    backup.restore_empty_archive(directory,name,url=url,mode=mode,
                                                 expected_receipt=source,confirm=confirm)
                    mark("RESTORED")
                    if quiescent() is not True:
                        raise tx.RecoveryRequired("restored runtime not quiescent")
                    mark("MIGRATING")
                    migrated = database.migrate_restored(release,self.config,source["revision"],
                                                          run_migrate_unit=self.units.start_migrate_unit)
                    if migrated["repo_heads"] != [head]:
                        raise tx.RecoveryRequired("restore head differs")
                    mark("MIGRATED")
                    if quiescent() is not True:
                        raise tx.RecoveryRequired("runtime changed before activation")
                    mark("ACTIVATING")
                    if self.units.resume_after_restore() is not True:
                        raise tx.RecoveryRequired("restore activation failed")
                    mark("VERIFYING")
                    if live_failure() is not None:
                        raise tx.RecoveryRequired("restored installation health failed")
                    if linked and self.dedicated:
                        observed=database.dedicated_restore_identity(**endpoint)
                        if any(observed[k]!=binding["database_after"][k] for k in ("system_identifier","database_oid")):
                            raise tx.RecoveryRequired("restored database identity differs")
                    mark("COMPLETE",status="VERIFIED")
                    return {"status":"RESTORED","revision":head,"pre_restore":safety["dump"]["name"]}
                except Exception:
                    # No automatic replay or drop after ambiguous DB effect.
                    mark(binding["phase"],status="RECOVERY_REQUIRED")
                    return {"status":"RECOVERY_REQUIRED","phase":binding["phase"],
                            "pre_restore":binding["pre_restore"]["dump"]["name"] if binding["pre_restore"] else None}

    def reconcile_restore(self, *, confirm,active_payload=None,active_doc=None,active_workspace=None):
        """Read-only postcondition reconciliation, never re-execute restore.

        Only an activation/verification interruption may be completed this
        way: data restore and migration must already be durably recorded.
        """
        if confirm != "RESTORE":
            raise ValueError("explicit RESTORE confirmation required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            linked=self._effective_maintenance_required(root)
            if linked:
                ctx=self._maintenance_context(root,"restore",active_payload=active_payload,
                    active_doc=active_doc,active_workspace=active_workspace)
                record=ctx["record"]
                receipt=ctx["entries"].get("restore",{})
                if receipt.get("phase") not in ("ACTIVATING","VERIFYING","COMPLETE"):
                    raise tx.RecoveryRequired("uncertain restore requires explicit operator recovery")
                release,_=self._maintenance_resources(ctx)
                if receipt.get("head")!=ctx["inputs"][2]:
                    raise tx.RecoveryRequired("restore active head differs")
                if self.dedicated:
                    endpoint=self.dedicated_restore_endpoint(database.read_config(release,self.config)["DATABASE_URL"])
                    expected=receipt.get("database_after")
                    observed=database.dedicated_restore_identity(**endpoint)
                    if not expected or any(observed[k]!=expected[k] for k in ("system_identifier","database_oid")):
                        raise tx.RecoveryRequired("restored database identity differs")
                def live_failure():
                    self._maintenance_resources(ctx)
                    return None
                def save_restore(binding):
                    self._maintenance_mark(ctx,"restore",binding)
            else:
                if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                    raise tx.RecoveryRequired("unexpected maintenance active bundle")
                record = _committed_install_record_locked(root,STATE,allow_restore=True)
                if any(record[k] != v for k,v in (
                        ("version",self.doc["version"]), ("artifact_sha256",self.doc["artifact_sha256"]),
                        ("plan_sha256",plan_digest(self.plan)), ("mode",self.plan["mode"]))):
                    raise tx.RecoveryRequired("restore reconciliation identity differs")
                receipt = self.read().get("restore",{})
                release=self.release
                live_failure=self.live_install_failure
                def save_restore(binding):
                    self.update(restore=binding)
            if receipt.get("status") == "VERIFIED":
                return {"status":"ALREADY_RESTORED"}
            if receipt.get("phase") not in ("ACTIVATING","VERIFYING"):
                raise tx.RecoveryRequired("uncertain restore requires explicit operator recovery")
            folder = STATE/"backups"
            with backup.private_directory(folder,self.verify_directory(folder)) as directory:
                for key in ("source","pre_restore"):
                    item = receipt[key]
                    if backup.verify_backup(directory,item["dump"]["name"],mode=record["mode"]) != item:
                        raise tx.RecoveryRequired("restore recovery backup changed")
                if live_failure() is not None:
                    raise tx.RecoveryRequired("restored installation not healthy")
                if database.migration_check(release,self.config,fresh=False)["repo_heads"] != [receipt["head"]]:
                    raise tx.RecoveryRequired("restored revision differs")
                save_restore({**receipt,"status":"VERIFIED","phase":"COMPLETE"})
            return {"status":"RESTORED","revision":receipt["head"]}


    def _upgrade_source_record(self, root):
        record = _committed_install_record_locked(root, STATE)
        if any(record[k] != v for k,v in (
                ("version",self.doc["version"]),("artifact_sha256",self.doc["artifact_sha256"]),
                ("plan_sha256",plan_digest(self.plan)),("mode",self.plan["mode"]))):
            raise tx.RecoveryRequired("upgrade source installation differs")
        if self.live_install_failure() is not None:
            raise tx.RecoveryRequired("upgrade source not healthy")
        self.units.maintenance_snapshot()
        return record

    def _successor_source(self,root,*,active_payload,active_doc,active_workspace,staged):
        """Admit the exact active bundle and terminal resource history for staging."""
        original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
        effective,active,reversal,_=self._active_lifecycle_locked(root)
        chain=upgrade.read_chain(root,original)
        if staged:
            if len(chain)<2 or chain[-1]["phase"] not in ("STAGING","STAGED"):
                raise tx.RecoveryRequired("linked staging intent missing")
            predecessors=chain[:-1]
        else:
            predecessors=chain
        if not predecessors or predecessors[-1]["status"] not in ("COMMITTED","ROLLED_BACK"):
            raise tx.RecoveryRequired("terminal predecessor required")
        source=original
        for row in predecessors:
            source=upgrade.terminal_source(source,row)
        source={**source,"history_origin":original}
        if any(source[k]!=effective[k] for k in ("version","artifact_sha256","mode","plan_sha256")):
            raise tx.RecoveryRequired("successor active identity differs")
        inputs=self._active_bundle_inputs(root,effective,active,reversal,history=tuple(predecessors),
            candidate_payload=active_payload,candidate_doc=active_doc,candidate_workspace=active_workspace)
        release,state=self._verify_effective_release(effective,active,reversal,*inputs,history=tuple(predecessors))
        self.units.maintenance_snapshot()
        return source,release,state,predecessors[-1]

    def _upgrade_candidate_inputs(self, candidate, candidate_doc, candidate_payload, workspace,
                                  *, source_release=None, source_state=None):
        """Read exact candidate compatibility evidence without live writes."""
        if candidate != ROOT / "releases" / candidate_doc["version"]:
            raise tx.RecoveryRequired("upgrade candidate path differs")
        payload_sha256 = verified_payload_digest(candidate_payload)
        release=self.release if source_release is None else source_release
        def snapshot_config():
            return self.backup_config_snapshot() if source_state is None else self.backup_config_snapshot(evidence=source_state)
        snapshot = snapshot_config()
        original = snapshot[str(self.config).lstrip("/")]
        body, configuration = upgrade.config_transition(release,candidate,original)
        revision = database.migration_check(release,self.config,fresh=False)["repo_heads"][0]
        # Canonical candidate validation uses the proposed env in a private
        # stage, not a changed live env. The root adapter reads it before
        # dropping privileges to the product service account.
        tx.protected_dir(workspace)
        with tempfile.TemporaryDirectory(prefix=".upgrade-env-",dir=workspace) as scratch:
            config = Path(scratch)/database.ENV_NAME
            fd = os.open(config,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,"wb") as stream:
                stream.write(body)
            head = database.pre_upgrade_existing(candidate,config,revision)
        if snapshot_config() != snapshot:
            raise tx.RecoveryRequired("upgrade configuration changed during admission")
        unit_changes = upgrade.unit_transition(release,candidate,dedicated=self.dedicated)
        package_actions = packages.planner.plan(candidate_payload/"debs",workspace,
                                                mode=self.plan["mode"])["install_actions"]
        if verified_payload_digest(candidate_payload)!=payload_sha256:
            raise tx.RecoveryRequired("candidate payload changed during admission")
        return dict(identity=identity(candidate),tree_sha256=prepare.sealed_tree_digest(candidate),
                    revision=revision,head=head,configuration=configuration,units=unit_changes,
                    package_actions=package_actions,payload_sha256=payload_sha256)

    def prepare_upgrade(self, candidate_payload, candidate_doc, candidate_trust, workspace, *,
                        active_payload=None, active_doc=None, active_workspace=None):
        """Prepare authenticated newer release at final path; old stays active.

        This is deliberately not activation authority. No package install,
        live config edit, service stop, migration, pointer switch or deletion.
        Partial candidates are retained with durable state for reconciliation.
        """
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        tx.protected_dir(candidate_payload)
        prepare.verifier.verify_inventory(candidate_payload)
        if prepare.verifier.profile_evidence(candidate_doc):
            raise tx.RecoveryRequired("optional MCP host lifecycle not qualified")
        with tx.exclusive(ROOT) as root:
            successor=exists(root/upgrade.RECEIPT)
            source_options=dict(active_payload=active_payload,active_doc=active_doc,active_workspace=active_workspace)
            if successor:
                record,release,state,previous=self._successor_source(root,**source_options,staged=False)
                context={"source_release":release,"source_state":state}
            else:
                if any(v is not None for v in source_options.values()):
                    raise tx.RecoveryRequired("unexpected active successor inputs")
                record=self._upgrade_source_record(root)
                context={}
            if not upgrade.version_order(record["version"],candidate_doc["version"]):
                return {"status":"VERSION_REFUSED","changed":False}
            candidate = root/"releases"/candidate_doc["version"]
            self.verify_directory(root/"releases")
            if exists(candidate):
                raise tx.RecoveryRequired("candidate release already exists")
            if successor:
                bound,row=upgrade.begin_successor(root,record["history_origin"],candidate_doc,expected_previous=previous)
                if bound!=record:
                    raise tx.RecoveryRequired("successor source binding differs")
            else:
                row=upgrade.begin(root,record,candidate_doc)
            try:
                result = prepare.prepare_candidate(candidate,candidate_payload,candidate_doc,
                                                   **candidate_trust)
                if result["canonical"]["signature_verified"] is not True:
                    raise tx.RecoveryRequired("candidate signature not confirmed")
                # Check sealed tree both before and after candidate code
                # reads its migration graph and configuration.
                tree = prepare.sealed_tree_digest(candidate)
                inputs = self._upgrade_candidate_inputs(candidate,candidate_doc,candidate_payload,workspace,**context)
                if inputs["tree_sha256"] != tree:
                    raise tx.RecoveryRequired("candidate changed during admission")
                if successor:
                    if self._successor_source(root,**source_options,staged=True)!=(record,release,state,previous):
                        raise tx.RecoveryRequired("successor source changed during preparation")
                elif self._upgrade_source_record(root) != record:
                    raise tx.RecoveryRequired("upgrade source changed during preparation")
                row = upgrade.candidate_evidence(record,row,**inputs)
                upgrade.write(root,record,row)
                return row
            except Exception:
                upgrade.write(root,record,{**row,"status":"RECOVERY_REQUIRED","phase":"STAGING"})
                raise

    def verify_upgrade_prepared(self,candidate_payload,candidate_doc,workspace,*,
                                active_payload=None,active_doc=None,active_workspace=None):
        """Revalidate exact readiness; no live effects and no fresh replay."""
        tx.protected_dir(candidate_payload)
        prepare.verifier.verify_inventory(candidate_payload)
        with tx.exclusive(ROOT) as root:
            latest=tx.read_json(root/upgrade.RECEIPT)
            if latest.get("previous_sha256") is not None:
                record,release,state,_=self._successor_source(root,active_payload=active_payload,
                    active_doc=active_doc,active_workspace=active_workspace,staged=True)
                context={"source_release":release,"source_state":state}
            else:
                if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                    raise tx.RecoveryRequired("unexpected active successor inputs")
                record=self._upgrade_source_record(root)
                context={}
            candidate = root/"releases"/candidate_doc["version"]
            candidate_ref = upgrade.release_identity(candidate_doc["version"],candidate_doc["artifact_sha256"])
            row = upgrade.read(root,record)
            # Do not execute candidate code until the recorded identity and
            # seal have been reverified against the protected stage receipt.
            if (row["status"] != "PREPARED" or row["candidate"] != candidate_ref
                    or not same_identity(candidate,row["candidate_identity"])
                    or prepare.sealed_tree_digest(candidate) != row["candidate_tree_sha256"]):
                raise tx.RecoveryRequired("prepared candidate identity changed")
            inputs = self._upgrade_candidate_inputs(candidate,candidate_doc,candidate_payload,workspace,**context)
            return upgrade.verify_prepared(root,record,candidate=candidate_ref,**inputs)


    def _execution_source(self,execution):
        """Derive the running transition's source from the protected history."""
        record=execution.record
        if record.get("previous_sha256") is None:
            return self.release,self.read(),()
        original=_committed_install_record_locked(ROOT,STATE,allow_upgrade=True)
        if (record.get("history_origin")!=original or original["version"]!=self.doc["version"]
                or original["artifact_sha256"]!=self.doc["artifact_sha256"]
                or original["plan_sha256"]!=plan_digest(self.plan) or original["mode"]!=self.plan["mode"]):
            raise tx.RecoveryRequired("linked execution original identity differs")
        chain=upgrade.read_chain(ROOT,original)
        if len(chain)<2 or chain[-1]!=execution.row:
            raise tx.RecoveryRequired("linked execution receipt differs")
        source=original
        for row in chain[:-1]:
            source=upgrade.terminal_source(source,row)
        if {**source,"history_origin":original}!=record:
            raise tx.RecoveryRequired("linked execution predecessor differs")
        release,state=self.history_resource_projection(self.read(),chain[:-1])
        if release.name!=record["version"]:
            raise tx.RecoveryRequired("linked execution release differs")
        return release,state,tuple(chain[:-1])

    def _collect_execution_resources(self,execution,*,candidate=False,maintenance=False,rollback_evidence=None):
        options={}
        if execution.record.get("previous_sha256") is not None:
            _,_,history=self._execution_source(execution)
            options["history"]=history
        if candidate:
            options["transition"]=execution.row
        if rollback_evidence is not None:
            options["rollback_evidence"]=rollback_evidence
        if maintenance:
            options["maintenance"]=True
        return self.collect_install_evidence(**options)

    def _require_upgrade_phase(self,execution,phase):
        if (execution.root != ROOT or execution.row["operation"]!="upgrade" or execution.row["phase"] != phase
                or execution.row["status"] != "RUNNING"
                or (execution.record.get("previous_sha256") is None and
                    (execution.record["version"] != self.doc["version"] or
                     execution.record["artifact_sha256"] != self.doc["artifact_sha256"]))
                or execution.record["plan_sha256"] != plan_digest(self.plan)
                or execution.record["mode"] != self.plan["mode"]
                or upgrade.read(ROOT,execution.record) != execution.row):
            raise tx.RecoveryRequired("upgrade effect phase or source differs")
        if execution.record.get("previous_sha256") is not None:
            self._execution_source(execution)
        candidate = ROOT/"releases"/execution.row["candidate"]["version"]
        if (not same_identity(candidate,execution.row["candidate_identity"])
                or prepare.sealed_tree_digest(candidate) != execution.row["candidate_tree_sha256"]):
            raise tx.RecoveryRequired("upgrade candidate seal changed")
        return candidate

    def upgrade_quiesce(self,execution):
        self._require_upgrade_phase(execution,"QUIESCING")
        if execution.record.get("previous_sha256") is not None:
            release,_,_=self._execution_source(execution)
            self._collect_execution_resources(execution)
            if (database.migration_check(release,self.config,fresh=False)["repo_heads"]!=[execution.row["source_revision"]]
                    or self.reinstall_health() is not True):
                raise tx.RecoveryRequired("linked upgrade source no longer healthy")
        elif self.live_install_failure() is not None:
            raise tx.RecoveryRequired("upgrade source no longer healthy")
        return self.units.quiesce_for_restore()

    def upgrade_capture(self,execution,*,external_recovery_identity=False):
        """Capture pre-upgrade backup after confirmed service quiescence.

        The caller owns the lifecycle lock and operator authorization.
        Reuse the same canonical backup engine and receipt verification.
        No config, package, unit or release-pointer changes here.
        """
        self._require_upgrade_phase(execution,"BACKING_UP")
        prepared = upgrade.prepared_view(execution.row)
        record = execution.record
        linked=record.get("previous_sha256") is not None
        release,state,_=self._execution_source(execution) if linked else (self.release,None,())
        def static_admission():
            if linked:
                self._collect_execution_resources(execution,maintenance=True)
                if not self.dedicated and database.read_config(release,self.config)["DATABASE_URL"]!=self.database_url:
                    raise tx.RecoveryRequired("linked external target differs")
            else:
                self.restore_static_admission()
        def snapshot_config():
            return self.backup_config_snapshot(evidence=state) if linked else self.backup_config_snapshot()
        static_admission()
        if not self.units.maintenance_stopped():
            raise tx.RecoveryRequired("upgrade runtime not stopped")
        url = database.read_config(release,self.config)["DATABASE_URL"]
        snapshot = snapshot_config()
        if hashlib.sha256(snapshot[str(self.config).lstrip("/")]).hexdigest() != prepared["configuration"]["before_sha256"]:
            raise tx.RecoveryRequired("upgrade source environment differs")
        revision = prepared["source_revision"]
        endpoint = self.dedicated_restore_endpoint(url) if self.dedicated else None
        def quiescent():
            self._require_upgrade_phase(execution,"BACKING_UP")
            static_admission()
            if (not self.units.maintenance_stopped()
                    or backup.require_no_other_sessions(url) is not True
                    or snapshot_config() != snapshot
                    or database.read_config(release,self.config)["DATABASE_URL"] != url
                    or database.migration_check(release,self.config,fresh=False)["repo_heads"] != [revision]):
                raise tx.RecoveryRequired("pre-upgrade source changed")
            return True
        quiescent()
        before = (database.dedicated_restore_identity(**endpoint) if endpoint else
                  backup.external_rollback_identity(url) if external_recovery_identity else None)
        if endpoint and before["sessions"] != 0:
            raise tx.RecoveryRequired("dedicated upgrade database has sessions")
        def revalidate():
            quiescent()
            if endpoint and database.dedicated_restore_identity(**endpoint) != before:
                raise tx.RecoveryRequired("dedicated upgrade database changed")
            if external_recovery_identity and not endpoint and backup.external_rollback_identity(url)!=before:
                raise tx.RecoveryRequired("external upgrade database identity changed")
            return True
        folder = STATE/"backups"
        directory_identity = self.verify_directory(folder)
        archived = backup.create_backup(release,folder,url=url,
            version=record["version"],artifact_sha256=record["artifact_sha256"],
            mode=record["mode"],revision=revision,expected_directory=directory_identity,
            config_files=snapshot,revalidate=revalidate)
        revalidate()
        with backup.private_directory(folder,directory_identity) as directory:
            name,row = upgrade.publish_upgrade_backup(directory,prepared,archived)
            if upgrade.verify_upgrade_backup(directory,name,prepared) != row:
                raise tx.RecoveryRequired("pre-upgrade receipt verification failed")
            evidence = backup.fingerprint(directory,name)
        return {"name":name,"sha256":evidence["sha256"],"database_before":before}

    def upgrade_verified_backup(self,execution):
        binding = execution.row["execution"].get("backup_receipt")
        if not isinstance(binding,dict) or not binding.get("name"):
            raise tx.RecoveryRequired("pre-upgrade backup missing")
        folder = STATE/"backups"
        with backup.private_directory(folder,self.verify_directory(folder)) as directory:
            row = upgrade.verify_upgrade_backup(directory,binding["name"],upgrade.prepared_view(execution.row))
            if backup.fingerprint(directory,binding["name"])["sha256"] != binding["sha256"]:
                raise tx.RecoveryRequired("pre-upgrade receipt bytes changed")
            cfg = row["backup"]["config"]
            files = backup.read_config_tar(directory,cfg["name"],cfg)
        return row,files

    def upgrade_configure(self,execution):
        candidate = self._require_upgrade_phase(execution,"CONFIGURING")
        if not self.units.maintenance_stopped():
            raise tx.RecoveryRequired("runtime active before config transition")
        row,files = self.upgrade_verified_backup(execution)
        original = files[str(self.config).lstrip("/")]
        release,state,history=self._execution_source(execution)
        snapshot=self.backup_config_snapshot(evidence=state) if history else self.backup_config_snapshot()
        if snapshot != files:
            raise tx.RecoveryRequired("pre-upgrade configuration backup differs")
        body,plan = upgrade.config_transition(release,candidate,original)
        if plan != execution.row["configuration"]:
            raise tx.RecoveryRequired("planned configuration changed")
        # Retain the canonical standalone env copy too, in the originally
        # owned env.d directory; no overwrite and no secret journal bytes.
        env_dir = ETC/"env.d"
        env_name = row["backup"]["dump"]["name"].removesuffix(".dump")+".env"
        env_identity = self.verify_directory(env_dir)
        execution.save(env_copy={"name":env_name,"sha256":plan["before_sha256"],"status":"PUBLISHING"})
        published = exclusive_file(env_dir,env_name,original,uid=os.geteuid(),gid=env_identity["gid"],
                                   mode=0o600,directory_identity=env_identity)
        directory = os.open(env_dir,os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            if upgrade.file_identity(os.fstat(directory)) != env_identity:
                raise tx.RecoveryRequired("environment backup directory changed")
            if upgrade.read_owned_at(directory,env_name,published,plan["before_sha256"],limit=65536)!=original:
                raise tx.RecoveryRequired("environment backup differs")
        finally:
            os.close(directory)
        execution.save(env_copy={"name":env_name,"sha256":plan["before_sha256"],
                                 "identity":published,"status":"PUBLISHED"})
        if body != original:
            upgrade.replace_owned_file(self.config,parent_identity=self.verify_directory(ETC),
                before={"identity":state["config_identity"],"sha256":state["config_sha256"]},
                after=body,record=lambda evidence:execution.record_file({"key":"configuration",**evidence}),
                limit=65536)
        return True

    def _verify_linked_candidate_units(self,execution,history):
        release,state=self.history_resource_projection(self.read(),history,pending_transition=execution.row)
        paths,_=services.inspect_published_files(release,ROOT,dedicated=self.dedicated,
            replacements=state["unit_repair"]["files"],historical_digests=self._original_unit_digests())
        return paths

    def upgrade_update_units(self,execution):
        candidate = self._require_upgrade_phase(execution,"UPDATING_UNITS")
        if not self.units.maintenance_stopped():
            raise tx.RecoveryRequired("runtime active before unit transition")
        self.upgrade_verified_backup(execution)
        release,state,history=self._execution_source(execution)
        replacements = state.get("unit_repair",{}).get("files",[])
        options={"historical_digests":self._original_unit_digests()} if history else {}
        if not services.apply_upgrade_files(release,candidate,ROOT,dedicated=self.dedicated,
            replacements=replacements,expected_changes=execution.row["units"],record=execution.record_file,**options):
            return False
        if history:
            return bool(self._verify_linked_candidate_units(execution,history))
        return bool(services.verify_upgrade_files(self.release,candidate,ROOT,dedicated=self.dedicated,
            replacements=replacements,transitions=execution.row["execution"]["files"]))


    def upgrade_switch(self,execution):
        candidate=self._require_upgrade_phase(execution,"SWITCHING")
        self.upgrade_verified_backup(execution)
        release,state,history=self._execution_source(execution)
        if history:
            self._verify_linked_candidate_units(execution,history)
        else:
            services.verify_upgrade_files(self.release,candidate,ROOT,dedicated=self.dedicated,
                replacements=state.get("unit_repair",{}).get("files",[]),
                transitions=execution.row["execution"]["files"])
        if execution.row["units"]:
            if not self.units.reload_upgrade_units():
                raise tx.RecoveryRequired("changed unit reload not confirmed")
        elif not self.units.maintenance_stopped():
            raise tx.RecoveryRequired("runtime not stopped before current switch")
        if tx.switch_current(ROOT,expected="releases/"+release.name,target="releases/"+candidate.name) is not True:
            return False
        return bool(self._collect_execution_resources(execution,candidate=True,maintenance=True))

    def _upgrade_candidate_check(self,execution,phase,*,stopped):
        candidate=self._require_upgrade_phase(execution,phase)
        self.upgrade_verified_backup(execution)
        self._collect_execution_resources(execution,candidate=True,maintenance=stopped)
        if stopped and not self.units.maintenance_stopped():
            raise tx.RecoveryRequired("candidate runtime not quiescent")
        values=database.read_config(candidate,self.config)
        url=values["DATABASE_URL"]
        if not self.dedicated and url!=self.database_url:
            raise tx.RecoveryRequired("candidate external endpoint changed")
        if stopped and backup.require_no_other_sessions(url) is not True:
            raise tx.RecoveryRequired("candidate database writers not quiescent")
        if self.dedicated:
            before=execution.row["execution"]["backup_receipt"]["database_before"]
            observed=database.dedicated_restore_identity(**self.dedicated_restore_endpoint(url))
            if any(observed[k]!=before[k] for k in ("system_identifier","database_oid")):
                raise tx.RecoveryRequired("candidate database identity changed")
        elif execution.row["execution"]["backup_receipt"].get("database_before") is not None:
            if backup.external_rollback_identity(url)!=execution.row["execution"]["backup_receipt"]["database_before"]:
                raise tx.RecoveryRequired("candidate external database identity changed")
        return candidate

    def upgrade_migrate(self,execution):
        candidate=self._upgrade_candidate_check(execution,"MIGRATING",stopped=True)
        result=database.migrate_restored(candidate,self.config,execution.row["source_revision"],
                                         run_migrate_unit=self.units.start_migrate_unit)
        return result["repo_heads"]==[execution.row["candidate_head"]]

    def upgrade_activate(self,execution):
        candidate=self._upgrade_candidate_check(execution,"ACTIVATING",stopped=True)
        if database.migration_check(candidate,self.config,fresh=False)["repo_heads"]!=[execution.row["candidate_head"]]:
            raise tx.RecoveryRequired("candidate migration head differs")
        return self.units.resume_after_restore()

    def upgrade_verify(self,execution,phase="VERIFYING"):
        candidate=self._upgrade_candidate_check(execution,phase,stopped=False)
        return (database.migration_check(candidate,self.config,fresh=False)["repo_heads"]==[execution.row["candidate_head"]]
                and self.reinstall_health() is True)

    def upgrade_commit(self,execution):
        if not self.upgrade_verify(execution,phase="COMMITTING"):
            raise tx.RecoveryRequired("candidate health not confirmed at commit")
        row=execution.row
        return {"candidate":row["candidate"],"source":row["source"],"head":row["candidate_head"],
                "tree_sha256":row["candidate_tree_sha256"],
                "configuration_sha256":row["configuration"]["after_sha256"],
                "plan_sha256":row["plan_sha256"],"backup_receipt":row["execution"]["backup_receipt"],
                "verified":True}

    def execute_prepared_upgrade(self,candidate_payload,candidate_doc,workspace,*,confirm,writers_quiesced=False,
                                 active_payload=None,active_doc=None,active_workspace=None,
                                 external_recovery_identity=False,allow_package_changes=False):
        """Internal ordered upgrade execution; explicit local package scope only.

        Explicit authorization is required. The public CLI is not enabled.
        If rollback needs uncertain database effects, retain evidence and
        return 6 rather than claim a destructive automatic recovery.
        """
        if confirm!="UPGRADE" or writers_quiesced is not True:
            raise ValueError("UPGRADE confirmation and exclusive writers required")
        if type(allow_package_changes) is not bool:
            raise ValueError("explicit package change scope must be boolean")
        if type(external_recovery_identity) is not bool or (external_recovery_identity and self.plan["mode"]!="external"):
            raise ValueError("external recovery identity opt-in requires external mode")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        tx.protected_dir(candidate_payload)
        prepare.verifier.verify_inventory(candidate_payload)
        with tx.exclusive(ROOT) as root:
            linked=exists(root/upgrade.RECEIPT) and tx.read_json(root/upgrade.RECEIPT).get("previous_sha256") is not None
            if linked:
                record,release,state,_=self._successor_source(root,active_payload=active_payload,
                    active_doc=active_doc,active_workspace=active_workspace,staged=True)
                context={"source_release":release,"source_state":state}
                chain=upgrade.read_chain(root,record["history_origin"])
                active=next((r for r in reversed(chain[:-1]) if r["status"]=="COMMITTED"),None)
                source_inputs=self._active_bundle_inputs(root,record,active,None,history=tuple(chain[:-1]),
                    candidate_payload=active_payload,candidate_doc=active_doc,candidate_workspace=active_workspace)
            else:
                if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                    raise tx.RecoveryRequired("unexpected active successor inputs")
                record=self._upgrade_source_record(root)
                context={}
            row=upgrade.read(root,record)
            candidate_ref=upgrade.release_identity(candidate_doc["version"],candidate_doc["artifact_sha256"])
            candidate=root/"releases"/candidate_ref["version"]
            if (row["status"]!="PREPARED" or row["candidate"]!=candidate_ref
                    or not same_identity(candidate,row["candidate_identity"])
                    or prepare.sealed_tree_digest(candidate)!=row["candidate_tree_sha256"]):
                raise tx.RecoveryRequired("upgrade candidate identity differs")
            inputs=self._upgrade_candidate_inputs(candidate,candidate_doc,candidate_payload,workspace,**context)
            prepared=upgrade.verify_prepared(root,record,candidate=candidate_ref,**inputs)
            if prepared["package_actions"] and allow_package_changes is not True:
                raise tx.RecoveryRequired("upgrade package changes require explicit scope")
            changing=bool(prepared["package_actions"])
            if changing and self.plan["mode"]=="external" and not external_recovery_identity:
                raise tx.RecoveryRequired("package changes require recorded external database identity")
            def source_closure():
                if linked or changing:
                    source_payload,source_workspace,_=source_inputs if linked else (self.payload,self.workspace,None)
                    if linked and active is not None:
                        if verified_payload_digest(source_payload)!=active.get("candidate_payload_sha256"):
                            raise tx.RecoveryRequired("active source payload changed")
                    else:
                        prepare.verifier.verify_inventory(source_payload)
                    if packages.planner.plan(source_payload/"debs",source_workspace,mode=record["mode"])["install_actions"]:
                        raise tx.RecoveryRequired("active source package closure changed")
            def closure(execution=None):
                source_closure()
                if verified_payload_digest(candidate_payload)!=prepared.get("candidate_payload_sha256"):
                    raise tx.RecoveryRequired("candidate payload inventory differs or unbound")
                observed=packages.planner.plan(candidate_payload/"debs",workspace,mode=self.plan["mode"])["install_actions"]
                applied=execution is not None and execution.row["execution"].get("package_transition",{}).get("status")=="APPLIED"
                expected=[] if applied else prepared["package_actions"]
                if not packages.same_actions(observed,expected):
                    raise tx.RecoveryRequired("candidate package closure changed")
                if applied:
                    upgrade.verify_transition_packages(root,execution.row,live=True)
            if linked or changing:
                closure()
            def guarded(callback,*,always=False):
                if not linked and not always and not changing:
                    return callback
                def run(execution):
                    closure(execution)
                    return callback(execution)
                return run
            def apply_changes(execution):
                self._require_upgrade_phase(execution,"BACKED_UP")
                closure(execution)
                self.upgrade_verified_backup(execution)
                source_release,_,_=self._execution_source(execution)
                def stopped_source():
                    self._collect_execution_resources(execution,maintenance=True)
                    url=database.read_config(source_release,self.config)["DATABASE_URL"]
                    if (not self.units.maintenance_stopped() or backup.require_no_other_sessions(url) is not True
                            or database.migration_check(source_release,self.config,fresh=False)["repo_heads"]!=[execution.row["source_revision"]]):
                        raise tx.RecoveryRequired("package transition source not quiescent")
                    before=execution.row["execution"]["backup_receipt"].get("database_before")
                    observed=(database.dedicated_restore_identity(**self.dedicated_restore_endpoint(url)) if self.dedicated
                              else backup.external_rollback_identity(url))
                    if before!=observed or (not self.dedicated and url!=self.database_url):
                        raise tx.RecoveryRequired("package transition database identity changed")
                stopped_source()
                directory=upgrade.package_transition_directory(root,execution.row)
                directory.mkdir(mode=0o700)
                tx.sync_dir(root)
                if packages.apply_packages(candidate_payload,workspace,directory,prepared["package_actions"],mode=record["mode"]) is not True:
                    return False
                source_closure()
                if verified_payload_digest(candidate_payload)!=prepared["candidate_payload_sha256"] or packages.planner.plan(candidate_payload/"debs",workspace,mode=record["mode"])["install_actions"]:
                    raise tx.RecoveryRequired("post-package candidate closure differs")
                stopped_source()
                return True
            def rollback(execution):
                source_closure()
                return self.upgrade_rollback_before_migration(execution)
            return upgrade.run_transition(root,record,prepared,quiesce=guarded(self.upgrade_quiesce),
                capture=guarded((lambda e:self.upgrade_capture(e,external_recovery_identity=True))
                    if external_recovery_identity else self.upgrade_capture),configure=guarded(self.upgrade_configure),
                update_units=guarded(self.upgrade_update_units),switch=guarded(self.upgrade_switch,always=True),
                migrate=guarded(self.upgrade_migrate),activate=guarded(self.upgrade_activate),
                verify=guarded(self.upgrade_verify,always=True),commit=guarded(self.upgrade_commit,always=True),
                rollback=rollback,**({"apply_package_changes":apply_changes} if changing else {}))

    def reconcile_upgrade(self,candidate_payload,candidate_doc,workspace,*,confirm,expected_receipt_sha256,
                          active_payload=None,active_doc=None,active_workspace=None):
        """Read-only postcondition recovery; only the protected receipt is updated."""
        if confirm!="UPGRADE":
            raise ValueError("explicit UPGRADE confirmation required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        tx.protected_dir(candidate_payload)
        prepare.verifier.verify_inventory(candidate_payload)
        with tx.exclusive(ROOT) as root:
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            if any(original[k]!=v for k,v in (("version",self.doc["version"]),
                    ("artifact_sha256",self.doc["artifact_sha256"]),("mode",self.plan["mode"]),
                    ("plan_sha256",plan_digest(self.plan)))):
                raise tx.RecoveryRequired("upgrade reconciliation original identity differs")
            chain=upgrade.read_chain(root,original)
            if not chain or not upgrade.upgrade_reconciliation_eligible(chain[-1]):
                raise tx.RecoveryRequired("upgrade effects require explicit recovery")
            row=chain[-1]
            if row["candidate"]!=upgrade.release_identity(candidate_doc["version"],candidate_doc["artifact_sha256"]):
                raise tx.RecoveryRequired("upgrade reconciliation candidate differs")
            history=tuple(chain[:-1])
            source,_=self.history_resource_projection(self.read(),history)
            active=next((r for r in reversed(history) if r["status"]=="COMMITTED"),None)
            if history:
                source_payload,source_workspace,_=self._active_bundle_inputs(root,{**original,**row["source"]},
                    active,None,history=history,candidate_payload=active_payload,candidate_doc=active_doc,
                    candidate_workspace=active_workspace)
            else:
                if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                    raise tx.RecoveryRequired("unexpected active source inputs")
                source_payload,source_workspace=self.payload,self.workspace
            candidate=root/"releases"/row["candidate"]["version"]
            def verify(e):
                if e.row!=row:
                    raise tx.RecoveryRequired("upgrade reconciliation plan differs")
                upgrade.verify_transition_packages(root,row,live=True)
                for payload,work,digest in ((candidate_payload,workspace,row.get("candidate_payload_sha256")),
                        (source_payload,source_workspace,active.get("candidate_payload_sha256") if active else None)):
                    observed=verified_payload_digest(payload)
                    if (digest is not None and observed!=digest
                            or packages.planner.plan(payload/"debs",work,mode=row["mode"])["install_actions"]):
                        raise tx.RecoveryRequired("upgrade reconciliation package closure differs")
                if not row.get("candidate_payload_sha256") or active is not None and not active.get("candidate_payload_sha256"):
                    raise tx.RecoveryRequired("upgrade reconciliation payload binding missing")
                _,files=self.upgrade_verified_backup(e)
                # Reuse canonical configuration transition from the exact archive.
                env_key=str(self.config).lstrip("/")
                archive_env=files[env_key] if env_key in files else files["etc/datarelay-control/datarelay-control.env"]
                body,plan=upgrade.config_transition(source,candidate,archive_env)
                if plan!=row["configuration"]:
                    raise tx.RecoveryRequired("upgrade reconciliation configuration plan differs")
                # Project the exact already-published file lineage, without
                # granting pending state ordinary active authority.
                if row["status"]=="COMMITTED":
                    _,state=self.history_resource_projection(self.read(),chain)
                    self.collect_install_evidence(history=tuple(chain))
                else:
                    _,state=self.history_resource_projection(self.read(),history,pending_transition=row)
                    self.collect_install_evidence(history=history,transition=row)
                snapshot=self.backup_config_snapshot(evidence=state)
                if snapshot[env_key]!=body:
                    raise tx.RecoveryRequired("upgrade reconciliation environment differs")
                for name,path in (("var/lib/datarelay-control/tls/server.crt",STATE/"tls/server.crt"),
                                  ("var/lib/datarelay-control/tls/server.key",STATE/"tls/server.key")):
                    key=str(path).lstrip("/")
                    if (snapshot[key]!=(files[key] if key in files else files[name])
                            and (row["status"]!="COMMITTED" or live_tls_state(state) is state)):
                        raise tx.RecoveryRequired("upgrade reconciliation TLS differs")
                url=database.read_config(candidate,self.config)["DATABASE_URL"]
                if self.dedicated:
                    before=row["execution"]["backup_receipt"].get("database_before")
                    observed=database.dedicated_restore_identity(**self.dedicated_restore_endpoint(url))
                    if not isinstance(before,dict) or any(observed.get(k)!=v for k,v in before.items() if k!="sessions"):
                        raise tx.RecoveryRequired("upgrade reconciliation database identity differs")
                elif url!=self.database_url:
                    raise tx.RecoveryRequired("upgrade reconciliation external endpoint differs")
                elif (row["execution"]["backup_receipt"].get("database_before") is not None
                        and backup.external_rollback_identity(url)!=row["execution"]["backup_receipt"]["database_before"]):
                    raise tx.RecoveryRequired("upgrade reconciliation external database identity differs")
                if (database.migration_check(candidate,self.config,fresh=False)["repo_heads"]!=[row["candidate_head"]]
                        or self.reinstall_health() is not True):
                    raise tx.RecoveryRequired("upgrade reconciliation candidate health differs")
                return {"candidate":row["candidate"],"source":row["source"],"head":row["candidate_head"],
                    "tree_sha256":row["candidate_tree_sha256"],"configuration_sha256":row["configuration"]["after_sha256"],
                    "plan_sha256":row["plan_sha256"],"backup_receipt":row["execution"]["backup_receipt"],"verified":True}
            return upgrade.reconcile_transition(root,original,confirm=confirm,
                expected_receipt_sha256=expected_receipt_sha256,verify=verify)

    def recover_upgrade_packages(self,candidate_payload,candidate_doc,workspace,*,expected_receipt_sha256,
            confirm,writers_quiesced=False,active_payload=None,active_doc=None,active_workspace=None,reconcile=False):
        """Explicit pre-migration recovery with verified retained packages only.

        Never invokes APT, DB restore, migration or package downgrade. Reconcile
        mode verifies an already-active restored source without starting units.
        """
        if confirm!="RECOVER" or type(reconcile) is not bool or (not reconcile and writers_quiesced is not True):
            raise ValueError("RECOVER confirmation and exclusive writers required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        tx.protected_dir(candidate_payload)
        prepare.verifier.verify_inventory(candidate_payload)
        with tx.exclusive(ROOT) as root:
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            if any(original[k]!=v for k,v in (("version",self.doc["version"]),
                    ("artifact_sha256",self.doc["artifact_sha256"]),("plan_sha256",plan_digest(self.plan)),("mode",self.plan["mode"]))):
                raise tx.RecoveryRequired("package recovery original identity differs")
            chain=upgrade.read_chain(root,original)
            if not chain or upgrade.digest(chain[-1])!=expected_receipt_sha256:
                raise tx.RecoveryRequired("package recovery receipt changed")
            row=chain[-1]
            if row["candidate"]!=upgrade.release_identity(candidate_doc["version"],candidate_doc["artifact_sha256"]):
                raise tx.RecoveryRequired("package recovery candidate differs")
            history=tuple(chain[:-1])
            source,state=self.history_resource_projection(self.read(),history)
            candidate=root/"releases"/row["candidate"]["version"]
            active=next((r for r in reversed(history) if r["status"]=="COMMITTED"),None)
            if history:
                source_payload,source_workspace,_=self._active_bundle_inputs(root,{**original,**row["source"]},
                    active,None,history=history,candidate_payload=active_payload,candidate_doc=active_doc,candidate_workspace=active_workspace)
            else:
                if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                    raise tx.RecoveryRequired("unexpected package recovery source inputs")
                source_payload,source_workspace=self.payload,self.workspace
            def closure(e,proof):
                if (not row.get("candidate_payload_sha256") or active is not None and not active.get("candidate_payload_sha256")
                        or not same_identity(candidate,row["candidate_identity"])
                        or prepare.sealed_tree_digest(candidate)!=row["candidate_tree_sha256"]):
                    raise tx.RecoveryRequired("package recovery release binding differs")
                for payload,work,expected in ((candidate_payload,workspace,row["candidate_payload_sha256"]),
                        (source_payload,source_workspace,active.get("candidate_payload_sha256") if active else None)):
                    if (expected is not None and verified_payload_digest(payload)!=expected
                            or packages.planner.plan(payload/"debs",work,mode=row["mode"])["install_actions"]):
                        raise tx.RecoveryRequired("retained packages not compatible with both releases")
                with packages.package_cleanup_lock():
                    if upgrade.package_application_proof(root,e.row)!=proof or packages.package_state()!=proof["after"]:
                        raise tx.RecoveryRequired("package recovery live package evidence differs")
                    receipt=tx.read_json(upgrade.package_transition_directory(root,e.row)/".install-packages.json")
                    for guard in receipt.get("guards",[]):
                        path=Path(guard["path"])
                        if path not in (packages.POLICY,packages.NO_MAIN) or path.exists() or path.is_symlink():
                            raise tx.RecoveryRequired("package recovery guard cleanup not confirmed")
            def database_check(e,*,stopped):
                _,files=self.upgrade_verified_backup(e)
                before=row["execution"]["backup_receipt"].get("database_before")
                archive_env=files.get(str(self.config).lstrip("/"),files.get("etc/datarelay-control/datarelay-control.env"))
                expected=database.bootstrap_module(source).parse_native_env(archive_env.decode())
                actual=database.read_config(source,self.config)
                url=actual["DATABASE_URL"]
                if any(not expected.get(k) or actual.get(k)!=expected[k] for k in ("DATABASE_URL","ENCRYPTION_KEY","GDC_PROTECTION_HASH_SALT")):
                    raise tx.RecoveryRequired("package recovery database or key identity differs")
                if not self.dedicated and url!=self.database_url:
                    raise tx.RecoveryRequired("package recovery external endpoint differs")
                observed=(database.dedicated_restore_identity(**self.dedicated_restore_endpoint(url)) if self.dedicated else backup.external_rollback_identity(url))
                if (not upgrade.recovery_database_identity(row["mode"],before) or set(observed)!=set(before)
                        or any(observed[k]!=v for k,v in before.items() if k!="sessions")
                        or stopped and (observed!=before or not self.units.maintenance_stopped() or backup.require_no_other_sessions(url) is not True)
                        or database.migration_check(source,self.config,fresh=False)["repo_heads"]!=[row["source_revision"]]):
                    raise tx.RecoveryRequired("package recovery source database differs")
                return files
            def admit(e,proof):
                closure(e,proof)
                database_check(e,stopped=True)
                return True
            def source_check(e,*,stopped):
                closure(e,e.row["execution"]["package_transition"]["proof"])
                evidence=e.row["execution"]["rollback_resources"]
                self._verify_rollback_projection(e.row,evidence,state=state)
                self._collect_execution_resources(e,maintenance=stopped,rollback_evidence=evidence)
                files=database_check(e,stopped=stopped)
                effective={**state,"config_identity":evidence["configuration"]["identity"],"config_sha256":evidence["configuration"]["sha256"]}
                snapshot=self.backup_config_snapshot(evidence=effective)
                for name,path in (("etc/datarelay-control/datarelay-control.env",self.config),
                        ("var/lib/datarelay-control/tls/server.crt",STATE/"tls/server.crt"),
                        ("var/lib/datarelay-control/tls/server.key",STATE/"tls/server.key")):
                    key=str(path).lstrip("/")
                    if snapshot[key]!=files.get(key,files.get(name)):
                        raise tx.RecoveryRequired("package recovery source config/TLS differs")
                return True
            def activate(e):
                source_check(e,stopped=True)
                return self.units.resume_after_restore()
            return upgrade.recover_package_transition(root,original,expected_receipt_sha256=expected_receipt_sha256,
                confirm=confirm,writers_quiesced=writers_quiesced,admit=admit,reverse=self._reverse_upgrade_resources,
                activate=activate,verify=lambda e:source_check(e,stopped=False) and self.reinstall_health() is True,reconcile=reconcile)

    def upgrade_rollback_before_migration(self,execution):
        """Reverse known files and pointer before any migration or activation.

        Preserve the original installation receipts. Reversal inode lineage
        remains in the protected transition receipt. Unknown effects, including
        any possible candidate DB writes, must not be automatically replayed.
        """
        row=execution.row
        effects=row["execution"]
        if (execution.root!=ROOT or row["phase"]!="ROLLING_BACK"
                or upgrade.read(ROOT,execution.record)!=row
                or effects["migration_possible"] or effects["activation_possible"]):
            return False
        evidence=self._reverse_upgrade_resources(execution)
        if not isinstance(evidence,dict):
            return False
        release,_,_=self._execution_source(execution)
        url=database.read_config(release,self.config)["DATABASE_URL"]
        if (not self.dedicated and url!=self.database_url) or backup.require_no_other_sessions(url) is not True:
            return False
        if database.migration_check(release,self.config,fresh=False)["repo_heads"]!=[row["source_revision"]]:
            return False
        execution.save(rollback_resources=evidence)
        if self.units.resume_after_restore() is not True:
            return False
        self._collect_execution_resources(execution,rollback_evidence=evidence)
        return (database.migration_check(release,self.config,fresh=False)["repo_heads"]==[row["source_revision"]]
                and self.reinstall_health() is True)

    def _reverse_upgrade_resources(self,execution):
        """Reverse known files/pointer with existing owned-file lineage. No DB or start effects."""
        row=execution.row
        effects=row["execution"]
        if (execution.root!=ROOT or row["phase"]!="ROLLING_BACK" or upgrade.read(ROOT,execution.record)!=row
                or (effects["migration_possible"] or effects["activation_possible"]) and
                    effects.get("recovery",{}).get("status")!="REVERSING"):
            return False
        release,state,history=self._execution_source(execution)
        if not history and (not same_identity(release,state["release_identity"])
                or prepare.sealed_tree_digest(release)!=state["release_tree_sha256"]):
            raise tx.RecoveryRequired("rollback source seal differs")
        source_target="releases/"+release.name
        candidate=ROOT/"releases"/row["candidate"]["version"]
        current=tx.current_target(ROOT)
        if current not in (source_target,"releases/"+candidate.name):
            raise tx.RecoveryRequired("rollback current differs")
        transitions=effects["files"]
        if transitions or current!=source_target:
            _,archive=self.upgrade_verified_backup(execution)
            snapshot=self.units.maintenance_snapshot(allow_reload=True)
            if any(value!="inactive" for value in snapshot.values()):
                raise tx.RecoveryRequired("runtime active during file rollback")
        else:
            archive=None
            if history:
                self._collect_execution_resources(execution,maintenance=True)
            else:
                self.restore_static_admission()
            if effects.get("package_recovery"):
                if not self.units.maintenance_stopped():
                    return False
            elif not self.units.quiesce_for_restore():
                return False
        config={"identity":state["config_identity"],"sha256":state["config_sha256"]}
        overlays={(r["kind"],r["name"]):dict(r) for r in state.get("unit_repair",{}).get("files",[])}
        inventory=services.expected_files(release,dedicated=self.dedicated)
        original=tx.read_json(ROOT/".install-units.json")
        baseline={(r["kind"],r["name"]):r for r in original["files"]}
        baseline.update(overlays)
        planned=[]
        seen=set()
        for item in transitions:
            key=item["key"]
            if key in seen:
                raise tx.RecoveryRequired("duplicate rollback file lineage")
            seen.add(key)
            if key=="configuration":
                if item["before"]!=config:
                    raise tx.RecoveryRequired("rollback configuration lineage differs")
                path=self.config
                body=archive.get(str(path).lstrip("/"),archive.get("etc/datarelay-control/datarelay-control.env"))
                if not isinstance(body,bytes):
                    raise tx.RecoveryRequired("rollback source configuration missing")
                unit_key=None
                parent=self.verify_directory(ETC)
            elif key.startswith("unit:"):
                _,kind,name=key.split(":",2)
                unit_key=(kind,name)
                if unit_key not in inventory or unit_key not in baseline:
                    raise tx.RecoveryRequired("rollback unit outside inventory")
                prior=baseline[unit_key]
                identity=item["before"]["identity"]
                if ((identity["device"],identity["inode"])!=(prior["device"],prior["inode"])
                        or item["before"]["sha256"]!=prior["sha256"]):
                    raise tx.RecoveryRequired("rollback unit lineage differs")
                path={"unit":services.SYSTEMD,"tmpfiles":services.TMPFILES_DIR}[kind]/name
                body=inventory[unit_key]
                parent=upgrade.file_identity(tx.protected_dir(path.parent).lstat())
            else:
                raise tx.RecoveryRequired("unexpected rollback file")
            if hashlib.sha256(body).hexdigest()!=item["before"]["sha256"]:
                raise tx.RecoveryRequired("rollback source bytes differ")
            # Preflight all effects before publishing any reverse replacement.
            upgrade.inspect_file_transition(path,item,parent_identity=parent)
            planned.append((key,path,item,body,unit_key))
        for key,path,item,body,unit_key in reversed(planned):
            restored=upgrade.revert_owned_file(path,item,body,
                record=lambda evidence:execution.record_file({"key":"rollback:"+key,**evidence}))
            if unit_key is None:
                config=restored
            else:
                overlays[unit_key]={"kind":unit_key[0],"name":unit_key[1],"status":"PUBLISHED",
                    "device":restored["identity"]["device"],"inode":restored["identity"]["inode"],
                    "sha256":restored["sha256"]}
        if current!=source_target and not tx.switch_current(ROOT,expected=current,target=source_target):
            return False
        evidence={"configuration":config,"units":list(overlays.values())}
        if history or effects.get("recovery") or effects.get("package_recovery"):
            self._verify_rollback_projection(execution.row,evidence,state=state)
        services.verify_published_files(release,ROOT,dedicated=self.dedicated,
            replacements=evidence["units"],**({"historical_digests":self._original_unit_digests()} if history else {}))
        if any(item[4] is not None for item in planned):
            if not self.units.reload_upgrade_units():
                return False
        self._collect_execution_resources(execution,maintenance=True,rollback_evidence=evidence)
        if not self.units.maintenance_stopped():
            return False
        return evidence

    def _active_lifecycle_locked(self, root):
        """Resolve the effective release under the existing lifecycle lock.

        Original installation receipts remain immutable. A pending transition
        is not an active authority; only verified terminal evidence is admitted.
        """
        record = _committed_install_record_locked(root, STATE, allow_upgrade=True)
        if (record["version"] != self.doc["version"] or record["artifact_sha256"] != self.doc["artifact_sha256"]
                or record["plan_sha256"] != plan_digest(self.plan) or record["mode"] != self.plan["mode"]):
            raise tx.RecoveryRequired("active lifecycle original identity differs")
        if not exists(root / upgrade.RECEIPT):
            return record, None, None, ()
        chain=upgrade.read_chain(root,record)
        row=chain[-1]
        if len(chain)>1 or row.get("execution",{}).get("maintenance"):
            # A staging successor has no live effects; any other unsettled
            # latest row is not authority to read or act on the host.
            if row["phase"] not in ("STAGING","STAGED") and row["status"] not in ("COMMITTED","ROLLED_BACK"):
                raise tx.RecoveryRequired("linked upgrade requires reconciliation")
            self.history_resource_projection(self.read(),chain)
            active=next((r for r in reversed(chain) if r["status"]=="COMMITTED"),None)
            effective={**record,**active["candidate"]} if active is not None else record
            return effective,active,None,tuple(chain)
        if row["phase"] in ("STAGING", "STAGED"):
            return record, None, None, ()
        if row["status"] == "COMMITTED":
            return {**record, **row["candidate"]}, row, None, ()
        if row["status"] == "ROLLED_BACK":
            effects = row["execution"]
            if not upgrade.verified_upgrade_reversal(row):
                raise tx.RecoveryRequired("rollback database effects require reconciliation")
            resources = effects.get("rollback_resources")
            if not isinstance(resources, dict):
                raise tx.RecoveryRequired("verified rollback resource evidence missing")
            if effects.get("package_transition"):
                upgrade.verify_transition_packages(root,row)
            self._verify_rollback_projection(row, resources)
            return record, None, resources, ()
        raise tx.RecoveryRequired("upgrade transition requires reconciliation")

    def _verify_rollback_projection(self, row, resources, *, state=None):
        """Bind effective rollback identities to the original and reversed file receipts."""
        state = self.read() if state is None else state
        configuration = {"identity":state["config_identity"], "sha256":state["config_sha256"]}
        replacements = {(r["kind"],r["name"]):dict(r)
                        for r in state.get("unit_repair",{}).get("files",[])}
        baseline = {(r["kind"],r["name"]):r
                    for r in tx.read_json(ROOT / ".install-units.json")["files"]}
        baseline.update(replacements)
        files = row["execution"]["files"]
        forward = {r["key"]:r for r in files if not r["key"].startswith("rollback:")}
        reverse = {r["key"][9:]:r for r in files if r["key"].startswith("rollback:")}
        if len(forward)+len(reverse)!=len(files) or not reverse.keys() <= forward.keys():
            raise tx.RecoveryRequired("rollback file receipt lineage differs")
        for key, item in forward.items():
            if key=="configuration":
                prior=configuration
            elif key.startswith("unit:"):
                _,kind,name=key.split(":",2)
                prior=baseline.get((kind,name))
                ident=item["before"]["identity"]
                if (prior is None or (prior["device"],prior["inode"],prior["sha256"]) !=
                        (ident["device"],ident["inode"],item["before"]["sha256"])):
                    raise tx.RecoveryRequired("rollback unit receipt lineage differs")
            else:
                raise tx.RecoveryRequired("unexpected rollback file")
            if key=="configuration" and item["before"]!=prior:
                raise tx.RecoveryRequired("rollback configuration receipt lineage differs")
            restored=reverse.get(key)
            if restored is None:
                # PUBLISHING can mean the atomic replacement never occurred.
                # The live resource check must confirm the original identity.
                if item["status"]!="PUBLISHING":
                    raise tx.RecoveryRequired("published upgrade file lacks reverse receipt")
                if key!="configuration":
                    replacements[(kind,name)]={"kind":kind,"name":name,"status":"PUBLISHED",
                        "device":prior["device"],"inode":prior["inode"],"sha256":prior["sha256"]}
                continue
            if (restored["status"]!="PUBLISHED"
                    or restored["before"]!={"identity":item["after_identity"],"sha256":item["after_sha256"]}
                    or restored["after_sha256"]!=item["before"]["sha256"]
                    or restored["parent_identity"]!=item["parent_identity"]):
                raise tx.RecoveryRequired("rollback reverse receipt lineage differs")
            final={"identity":restored["after_identity"],"sha256":restored["after_sha256"]}
            if key=="configuration":
                configuration=final
            else:
                replacements[(kind,name)]={"kind":kind,"name":name,"status":"PUBLISHED",
                    "device":final["identity"]["device"],"inode":final["identity"]["inode"],
                    "sha256":final["sha256"]}
        if (resources.get("configuration")!=configuration
                or not isinstance(resources.get("units"),list)
                or len(resources["units"])!=len(replacements)
                or {(r["kind"],r["name"]):r for r in resources["units"]}!=replacements):
            raise tx.RecoveryRequired("rollback resource projection differs")

    def plan_uncertain_upgrade_recovery(self, *, expected_receipt_sha256):
        """Read-only archive/receipt assessment; no live database or service effects."""
        with tx.exclusive(ROOT) as root:
            original = _committed_install_record_locked(root, STATE, allow_upgrade=True)
            if any(original[k] != v for k, v in (
                    ("version", self.doc["version"]), ("artifact_sha256", self.doc["artifact_sha256"]),
                    ("mode", self.plan["mode"]), ("plan_sha256", plan_digest(self.plan)))):
                raise tx.RecoveryRequired("recovery original identity differs")
            folder = STATE / "backups"
            with backup.private_directory(folder, self.verify_directory(folder)) as directory:
                return upgrade.uncertain_upgrade_recovery_plan(root, original, directory,
                    expected_receipt_sha256=expected_receipt_sha256)

    def prepare_uncertain_upgrade_recovery(self,candidate_payload,candidate_doc,workspace,*,
            expected_receipt_sha256,expected_plan_sha256,confirm,writers_quiesced=False,
            active_payload=None,active_doc=None,active_workspace=None):
        """Prepare an explicit recovery safety backup of an already stopped host.

        Unknown DB contents are not treated as healthy. Only the recorded
        source or candidate revision and exact historical DB identity qualify.
        No stop/start, DB restore, pointer or configuration effect occurs here.
        """
        if confirm != "RECOVER" or writers_quiesced is not True:
            raise ValueError("RECOVER confirmation and exclusive writers required")
        return self._uncertain_upgrade_recovery(candidate_payload,candidate_doc,workspace,
            expected_receipt_sha256=expected_receipt_sha256,expected_plan_sha256=expected_plan_sha256,
            confirm=confirm,writers_quiesced=writers_quiesced,active_payload=active_payload,
            active_doc=active_doc,active_workspace=active_workspace,action="prepare")

    def restore_uncertain_upgrade_database(self,candidate_payload,candidate_doc,workspace,*,
            expected_receipt_sha256,confirm,writers_quiesced=False,
            active_payload=None,active_doc=None,active_workspace=None):
        """Internal explicit database restore only; never automatically replay.

        Dedicated recreation requires separate live authorization. An external
        DBA must first empty the exact recorded database while keeping writers
        excluded. This path never empties an external database.
        """
        if confirm!="RESTORE" or writers_quiesced is not True:
            raise ValueError("RESTORE confirmation and exclusive writers required")
        return self._uncertain_upgrade_recovery(candidate_payload,candidate_doc,workspace,
            expected_receipt_sha256=expected_receipt_sha256,expected_plan_sha256=None,
            confirm=confirm,writers_quiesced=writers_quiesced,active_payload=active_payload,
            active_doc=active_doc,active_workspace=active_workspace,action="restore")

    def complete_uncertain_upgrade_recovery(self,candidate_payload,candidate_doc,workspace,*,
            expected_receipt_sha256,confirm,writers_quiesced=False,
            active_payload=None,active_doc=None,active_workspace=None):
        """Explicitly reverse resources and activate the verified restored source."""
        if confirm!="RECOVER" or writers_quiesced is not True:
            raise ValueError("RECOVER confirmation and exclusive writers required")
        return self._uncertain_upgrade_recovery(candidate_payload,candidate_doc,workspace,
            expected_receipt_sha256=expected_receipt_sha256,expected_plan_sha256=None,
            confirm=confirm,writers_quiesced=writers_quiesced,active_payload=active_payload,
            active_doc=active_doc,active_workspace=active_workspace,action="complete")

    def reconcile_uncertain_upgrade_recovery(self,candidate_payload,candidate_doc,workspace,*,
            expected_receipt_sha256,confirm,active_payload=None,active_doc=None,active_workspace=None):
        """Read-only live-source reconciliation after durable activation intent."""
        if confirm!="RECOVER":
            raise ValueError("RECOVER confirmation required")
        return self._uncertain_upgrade_recovery(candidate_payload,candidate_doc,workspace,
            expected_receipt_sha256=expected_receipt_sha256,expected_plan_sha256=None,
            confirm=confirm,writers_quiesced=False,active_payload=active_payload,
            active_doc=active_doc,active_workspace=active_workspace,action="reconcile")

    def _uncertain_upgrade_recovery(self,candidate_payload,candidate_doc,workspace,*,
            expected_receipt_sha256,expected_plan_sha256,confirm,writers_quiesced,
            active_payload,active_doc,active_workspace,action):
        """Shared recovery resource admission; callers hold explicit effect scope."""
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        tx.protected_dir(candidate_payload)
        prepare.verifier.verify_inventory(candidate_payload)
        with tx.exclusive(ROOT) as root:
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            if any(original[k]!=v for k,v in (("version",self.doc["version"]),
                    ("artifact_sha256",self.doc["artifact_sha256"]),("mode",self.plan["mode"]),
                    ("plan_sha256",plan_digest(self.plan)))):
                raise tx.RecoveryRequired("recovery original identity differs")
            chain=upgrade.read_chain(root,original)
            if not chain or upgrade.digest(chain[-1])!=expected_receipt_sha256:
                raise tx.RecoveryRequired("recovery receipt changed")
            row=chain[-1]
            if (row["candidate"]!=upgrade.release_identity(candidate_doc["version"],candidate_doc["artifact_sha256"])
                    or not row.get("candidate_payload_sha256")):
                raise tx.RecoveryRequired("recovery candidate or package plan differs")
            history=tuple(chain[:-1])
            source,_=self.history_resource_projection(self.read(),history)
            candidate=root/"releases"/row["candidate"]["version"]
            active=next((r for r in reversed(history) if r["status"]=="COMMITTED"),None)
            if history:
                source_payload,source_workspace,_=self._active_bundle_inputs(root,{**original,**row["source"]},
                    active,None,history=history,candidate_payload=active_payload,candidate_doc=active_doc,
                    candidate_workspace=active_workspace)
            else:
                if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                    raise tx.RecoveryRequired("unexpected recovery source bundle")
                source_payload,source_workspace=self.payload,self.workspace
            folder=STATE/"backups"
            directory_identity=self.verify_directory(folder)
            snapshot_binding={}
            with backup.private_directory(folder,directory_identity) as directory:
                def closure():
                    upgrade.verify_transition_packages(root,row,live=True)
                    for payload,work,expected in ((candidate_payload,workspace,row["candidate_payload_sha256"]),
                            (source_payload,source_workspace,active.get("candidate_payload_sha256") if active else None)):
                        observed=verified_payload_digest(payload)
                        if (expected is not None and expected!=observed
                                or packages.planner.plan(payload/"debs",work,mode=row["mode"])["install_actions"]):
                            raise tx.RecoveryRequired("recovery package closure differs")
                    if active is not None and not active.get("candidate_payload_sha256"):
                        raise tx.RecoveryRequired("recovery source payload binding missing")
                    if self.verify_directory(folder)!=directory_identity:
                        raise tx.RecoveryRequired("recovery backup directory changed")
                def admit(e,*,empty=False,expected_identity=None,expected_revision=None):
                    closure()
                    _,files=self.upgrade_verified_backup(e)
                    _,state=self.history_resource_projection(self.read(),history,pending_transition=e.row,
                                                             recovery_pending=True)
                    self.collect_install_evidence(history=history,transition=e.row,maintenance=True,
                                                  recovery_pending=True)
                    snapshot=self.backup_config_snapshot(evidence=state)
                    env_key=str(self.config).lstrip("/")
                    original_env=files.get(env_key,files.get("etc/datarelay-control/datarelay-control.env"))
                    body,config_plan=upgrade.config_transition(source,candidate,original_env)
                    if config_plan!=row["configuration"] or snapshot[env_key]!=body:
                        raise tx.RecoveryRequired("recovery configuration lineage differs")
                    for name,path in (("var/lib/datarelay-control/tls/server.crt",STATE/"tls/server.crt"),
                                      ("var/lib/datarelay-control/tls/server.key",STATE/"tls/server.key")):
                        key=str(path).lstrip("/")
                        if snapshot[key]!=files.get(key,files.get(name)):
                            raise tx.RecoveryRequired("recovery TLS lineage differs")
                    url=database.read_config(candidate,self.config)["DATABASE_URL"]
                    if (not self.dedicated and url!=self.database_url or not self.units.maintenance_stopped()
                            or backup.require_no_other_sessions(url) is not True):
                        raise tx.RecoveryRequired("recovery endpoint or writer exclusion differs")
                    if self.dedicated:
                        observed=database.dedicated_restore_identity(**self.dedicated_restore_endpoint(url))
                    else:
                        observed=backup.external_rollback_identity(url)
                    current={"url":url,"snapshot":snapshot}
                    if snapshot_binding and snapshot_binding!=current:
                        raise tx.RecoveryRequired("recovery configuration changed during backup")
                    snapshot_binding.update(current)
                    if expected_identity is not None and observed!=expected_identity:
                        raise tx.RecoveryRequired("recovery database identity differs")
                    if empty:
                        backup.require_empty_target(backup.connection_env(url))
                        return {"database_identity":observed,"revision":None}
                    revision=None
                    for possible in dict.fromkeys((row["source_revision"],row["candidate_head"])):
                        try:
                            if database.pre_upgrade_existing(candidate,self.config,possible)==row["candidate_head"]:
                                revision=possible
                                break
                        except RuntimeError:
                            continue
                    if revision is None or (expected_revision is not None and revision!=expected_revision):
                        raise tx.RecoveryRequired("recovery live revision is not a known boundary")
                    return {"database_identity":observed,"revision":revision}
                def capture(e,live,unchanged):
                    archived=backup.create_backup(candidate,folder,url=snapshot_binding["url"],
                        version=row["candidate"]["version"],artifact_sha256=row["candidate"]["artifact_sha256"],
                        mode=row["mode"],revision=live["revision"],expected_directory=directory_identity,
                        config_files=snapshot_binding["snapshot"],revalidate=unchanged)
                    cfg=archived["config"]
                    verified=backup.read_config_tar(directory,cfg["name"],cfg)
                    for name,path in (("etc/datarelay-control/datarelay-control.env",self.config),
                                      ("var/lib/datarelay-control/tls/server.crt",STATE/"tls/server.crt"),
                                      ("var/lib/datarelay-control/tls/server.key",STATE/"tls/server.key")):
                        if verified[name]!=snapshot_binding["snapshot"][str(path).lstrip("/")]:
                            raise tx.RecoveryRequired("recovery safety archive configuration differs")
                    return archived
                if action=="restore":
                    entry=row["execution"].get("recovery",{})
                    def admit_restore(e):
                        live=admit(e,empty=not self.dedicated,
                            expected_identity=entry["database_identity"],
                            expected_revision=entry["revision"] if self.dedicated else None)
                        return live["database_identity"]
                    def restore(e,archive):
                        before=admit_restore(e)
                        url=snapshot_binding["url"]
                        if self.dedicated:
                            after=database.recreate_dedicated_database(**self.dedicated_restore_endpoint(url),
                                expected=before,confirm="RESTORE")
                        else:
                            after=before
                        admit(e,empty=True,expected_identity=after)
                        if upgrade.verify_uncertain_recovery_archives(directory,e.row)!=archive:
                            raise tx.RecoveryRequired("recovery restore archive changed")
                        result=backup.restore_empty_archive(directory,archive["dump"]["name"],url=url,
                            mode=row["mode"],expected_receipt=archive,confirm="RESTORE")
                        if result!=archive:
                            raise tx.RecoveryRequired("uncertain recovery restore receipt differs")
                        return {"archive":result["dump"],"revision":row["source_revision"],"database_identity":after}
                    def verify(e,proof):
                        admit(e,expected_identity=proof["database_identity"],expected_revision=row["source_revision"])
                        return True
                    return upgrade.restore_uncertain_recovery_database(root,original,directory,
                        expected_receipt_sha256=expected_receipt_sha256,confirm=confirm,
                        writers_quiesced=writers_quiesced,admit=admit_restore,restore=restore,verify=verify)
                if action in ("complete","reconcile"):
                    entry=row["execution"].get("recovery",{})
                    def admit_complete(e):
                        admit(e,expected_identity=entry["restore"]["database_identity"],expected_revision=row["source_revision"])
                        return True
                    def source_check(e,*,stopped):
                        closure()
                        evidence=e.row["execution"]["rollback_resources"]
                        _,state,_=self._execution_source(e)
                        self._verify_rollback_projection(e.row,evidence,state=state)
                        self._collect_execution_resources(e,maintenance=stopped,rollback_evidence=evidence)
                        _,files=self.upgrade_verified_backup(e)
                        effective={**state,"config_identity":evidence["configuration"]["identity"],
                                   "config_sha256":evidence["configuration"]["sha256"]}
                        snapshot=self.backup_config_snapshot(evidence=effective)
                        for name,path in (("etc/datarelay-control/datarelay-control.env",self.config),
                                          ("var/lib/datarelay-control/tls/server.crt",STATE/"tls/server.crt"),
                                          ("var/lib/datarelay-control/tls/server.key",STATE/"tls/server.key")):
                            key=str(path).lstrip("/")
                            if snapshot[key]!=files.get(key,files.get(name)):
                                raise tx.RecoveryRequired("recovered source archive configuration differs")
                        url=database.read_config(source,self.config)["DATABASE_URL"]
                        if (snapshot_binding and url!=snapshot_binding["url"] or
                                not self.dedicated and url!=self.database_url):
                            raise tx.RecoveryRequired("recovered source endpoint differs")
                        if self.dedicated:
                            observed=database.dedicated_restore_identity(**self.dedicated_restore_endpoint(url))
                        else:
                            observed=backup.external_rollback_identity(url)
                        expected=entry["restore"]["database_identity"]
                        if (set(observed)!=set(expected) or any(observed[k]!=v for k,v in expected.items() if k!="sessions")
                                or stopped and (observed!=expected or not self.units.maintenance_stopped()
                                    or backup.require_no_other_sessions(url) is not True)):
                            raise tx.RecoveryRequired("recovered source database identity or writers differ")
                        if database.migration_check(source,self.config,fresh=False)["repo_heads"]!=[row["source_revision"]]:
                            raise tx.RecoveryRequired("recovered source revision differs")
                        upgrade.verify_uncertain_recovery_archives(directory,e.row)
                        return True
                    def activate(e):
                        source_check(e,stopped=True)
                        return self.units.resume_after_restore()
                    def verify(e):
                        return source_check(e,stopped=False) and self.reinstall_health() is True
                    if action=="reconcile":
                        return upgrade.reconcile_uncertain_recovery_completion(root,original,directory,
                            expected_receipt_sha256=expected_receipt_sha256,confirm=confirm,verify=verify)
                    return upgrade.complete_uncertain_recovery(root,original,directory,
                        expected_receipt_sha256=expected_receipt_sha256,confirm=confirm,
                        writers_quiesced=writers_quiesced,admit=admit_complete,
                        reverse=self._reverse_upgrade_resources,activate=activate,verify=verify)
                if action!="prepare":
                    raise ValueError("invalid uncertain recovery action")
                return upgrade.prepare_uncertain_recovery(root,original,directory,
                    expected_receipt_sha256=expected_receipt_sha256,expected_plan_sha256=expected_plan_sha256,
                    confirm=confirm,writers_quiesced=writers_quiesced,admit=admit,capture=capture)

    def _archive_retention_locked(self,ctx):
        root=ctx["root"]
        chain=ctx["history"]
        active,_=self._maintenance_resources(ctx)
        original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
        retired=upgrade.retired_releases(original,chain)
        versions=[v for v in upgrade.committed_versions(original,chain) if v["version"] not in retired]
        if active.name!=versions[0]["version"] or tx.current_target(root)!="releases/"+active.name:
            raise tx.RecoveryRequired("retention active release differs")
        plan=upgrade.retained_releases(versions[0],versions)
        state=self.read()
        seals={original["version"]:(state["release_identity"],state["release_tree_sha256"])}
        for row in chain:
            if row["status"]!="COMMITTED":
                continue
            version=row["candidate"]["version"]
            evidence=row["candidate_identity"],row["candidate_tree_sha256"]
            if version in seals and seals[version]!=evidence:
                raise tx.RecoveryRequired("retention historical seal lineage differs")
            seals[version]=evidence
        archived=[]
        for candidate in plan["cleanup_candidates"]:
            version=candidate["version"]
            expected_identity,sha256=seals[version]
            archive_release_seal(root,root/"releases"/version,expected_identity=expected_identity,
                sha256=sha256,required_files=services.expected_file_paths(dedicated=self.dedicated).values())
            archived.append({**candidate,"identity":expected_identity,"tree_sha256":sha256})
        if upgrade.read_chain(root,original)!=list(chain) or tx.current_target(root)!="releases/"+active.name:
            raise tx.RecoveryRequired("retention lifecycle changed during archive")
        return {"status":"EVIDENCE_ARCHIVED","history_sha256":upgrade.digest(chain[-1]),
                "keep":plan["keep"],"archived":archived}

    def archive_retention_evidence(self, *, expected_history_sha256, active_payload,
                                   active_doc, active_workspace):
        """Prepare immutable evidence for old committed releases, without cleanup."""
        with tx.exclusive(ROOT) as root:
            ctx=self._maintenance_context(root,"retention",active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace,allow_pending=False)
            if upgrade.digest(ctx["latest"])!=expected_history_sha256:
                raise tx.RecoveryRequired("retention history changed")
            return self._archive_retention_locked(ctx)

    def _remove_retired_release(self,root,entry,*,parent_identity):
        """Delete only a receipt-owned tree in the fixed private release layout.

        A no-replace rename isolates the tree before removal. An interrupted
        removal may resume only when every remaining record is a verified
        subset of the original manifest, with no foreign entries or mounts.
        """
        parent=tx.protected_dir(root/"releases")
        name=entry["version"]
        if not tx.VERSION.fullmatch(name):
            raise tx.RecoveryRequired("retention release path differs")
        source=parent/name
        quarantined=parent/(".retired-"+name+"-"+entry["tree_sha256"])
        sha=entry["tree_sha256"]
        ident=entry["identity"]
        def check_parent():
            if not same_identity(parent,parent_identity):
                raise tx.RecoveryRequired("retention release directory changed")
        def check_tree(path,*,partial):
            check_parent()
            if not same_identity(path,ident):
                raise tx.RecoveryRequired("retention release inode differs")
            # Refuse mounted filesystems including same-device bind mounts.
            with open("/proc/self/mountinfo","r") as stream:
                for line in stream:
                    mount=Path(re.sub(r"\\([0-7]{3})",lambda m:chr(int(m[1],8)),line.split()[4]))
                    if mount==path or path in mount.parents:
                        raise tx.RecoveryRequired("retention tree contains mount")
            if partial:
                read_archived_release_seal(root,sha,remaining_records=prepare.sealed_tree_manifest(
                    path,allow_dangling_links=True))
            elif prepare.sealed_tree_digest(path)!=sha:
                raise tx.RecoveryRequired("retention release seal differs")
            if not same_identity(path,ident):
                raise tx.RecoveryRequired("retention release inode changed")
        check_parent()
        read_archived_release_seal(root,sha,required_files=services.expected_file_paths(dedicated=self.dedicated).values())
        if tx.current_target(root)=="releases/"+name:
            raise tx.RecoveryRequired("cannot retire active release")
        if exists(source):
            if exists(quarantined):
                raise tx.RecoveryRequired("retention quarantine already exists")
            check_tree(source,partial=False)
            tx.rename_noreplace(source,quarantined)
            tx.sync_dir(parent)
        if exists(quarantined):
            check_tree(quarantined,partial=True)
            if not shutil.rmtree.avoids_symlink_attacks:
                raise tx.RecoveryRequired("safe retention removal unavailable")
            fd=os.open(parent,os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                if upgrade.file_identity(os.fstat(fd))!=parent_identity or not same_identity(quarantined,ident):
                    raise tx.RecoveryRequired("retention removal identity changed")
                shutil.rmtree(quarantined.name,dir_fd=fd)
                os.fsync(fd)
            finally:
                os.close(fd)
        check_parent()
        if exists(source) or exists(quarantined):
            raise tx.RecoveryRequired("retention removal incomplete")
        tx.sync_dir(parent)

    def execute_release_retention(self, *, expected_history_sha256, confirm, active_payload,
                                  active_doc, active_workspace, reconcile=False):
        """Explicit internal cleanup; never called by ordinary upgrade or repair."""
        if confirm!="PRUNE" or type(reconcile) is not bool:
            raise ValueError("PRUNE confirmation required")
        with tx.exclusive(ROOT) as root:
            ctx=self._maintenance_context(root,"retention",active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace,allow_pending=reconcile)
            if upgrade.digest(ctx["latest"])!=expected_history_sha256:
                raise tx.RecoveryRequired("retention history changed")
            entry=ctx["entries"].get("retention")
            if reconcile:
                if entry is None or entry["status"]!="REMOVING":
                    raise tx.RecoveryRequired("no interrupted retention to reconcile")
                self._maintenance_resources(ctx,retention_pending=True)
            else:
                plan=self._archive_retention_locked(ctx)
                if not plan["archived"]:
                    return {"status":"NOOP","history_sha256":expected_history_sha256,"retired":[]}
                if entry is not None:
                    raise tx.RecoveryRequired("retention receipt already exists for transition")
                self._maintenance_mark(ctx,"retention",dict(status="REMOVING",releases=plan["archived"]))
                entry=ctx["entries"]["retention"]
            parent_identity=self.verify_directory(root/"releases")
            for item in entry["releases"]:
                self._maintenance_resources(ctx,retention_pending=True)
                self._remove_retired_release(root,item,parent_identity=parent_identity)
            self._maintenance_resources(ctx,retention_pending=True)
            self._maintenance_mark(ctx,"retention",dict(status="VERIFIED",releases=entry["releases"]))
            return {"status":"RETIRED","history_sha256":upgrade.digest(ctx["latest"]),
                    "retired":entry["releases"]}

    def plan_uninstall(self, *, active_payload=None, active_doc=None, active_workspace=None):
        """Read-only keep-data removal inventory; no authority to remove files."""
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            return self._plan_uninstall_locked(root,active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace)

    def _plan_uninstall_locked(self,root,*,active_payload=None,active_doc=None,active_workspace=None):
        require_unmounted_tree(root)
        original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
        if any(original[k]!=v for k,v in (
                ("version",self.doc["version"]),("artifact_sha256",self.doc["artifact_sha256"]),
                ("plan_sha256",plan_digest(self.plan)),("mode",self.plan["mode"]))):
            raise tx.RecoveryRequired("uninstall original identity differs")
        chain=upgrade.read_chain(root,original)
        inputs=dict(active_payload=active_payload,active_doc=active_doc,active_workspace=active_workspace)
        if chain:
            ctx=self._maintenance_context(root,"restore",**inputs,allow_pending=False)
            release,state=self._maintenance_resources(ctx)
            active_identity=upgrade.release_identity(ctx["binding"]["version"],ctx["binding"]["artifact_sha256"])
            retained_revision=ctx["inputs"][2]
        else:
            if any(v is not None for v in inputs.values()):
                raise tx.RecoveryRequired("unexpected uninstall active bundle")
            if self.live_install_failure() is not None:
                raise tx.RecoveryRequired("uninstall installed source differs")
            release,state=self.release,self.read()
            if not self.dedicated and database.read_config(release,self.config)["DATABASE_URL"]!=self.database_url:
                raise tx.RecoveryRequired("uninstall database endpoint differs")
            active_identity=upgrade.release_identity(original["version"],original["artifact_sha256"])
            retained_revision=database.migration_check(release,self.config,fresh=False)["repo_heads"][0]
        # Uninstall must remain possible when a restricted external role
        # cannot observe the server identifier. Such evidence cannot later
        # authorize retained-data reinstall.
        retained_database=None
        try:
            retained_database=self.retained_database_identity(release)
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError):
            pass
        # Loaded definitions must also match the verified files before any
        # later stop/disable effect. Do not infer ownership from names.
        self.units.maintenance_snapshot()
        releases_parent=root/"releases"
        parent_identity=self.verify_directory(releases_parent)
        base=self.read()
        seals={self.release.name:(base["release_identity"],base["release_tree_sha256"])}
        for row in chain:
            if row["status"] not in ("COMMITTED","ROLLED_BACK"):
                raise tx.RecoveryRequired("uninstall requires settled transition")
            version=row["candidate"]["version"]
            evidence=row["candidate_identity"],row["candidate_tree_sha256"]
            if version in seals and seals[version]!=evidence:
                raise tx.RecoveryRequired("uninstall release lineage differs")
            seals[version]=evidence
        retired=upgrade.retired_releases(original,chain)
        available={name:evidence for name,evidence in seals.items() if name not in retired}
        if {p.name for p in releases_parent.iterdir()}!=set(available):
            raise tx.RecoveryRequired("uninstall release inventory includes unknown or missing paths")
        release_rows=[]
        for name,(ident,sha) in sorted(available.items()):
            path=releases_parent/name
            if not same_identity(path,ident) or prepare.sealed_tree_digest(path)!=sha:
                raise tx.RecoveryRequired("uninstall release seal differs")
            release_rows.append({"version":name,"identity":ident,"tree_sha256":sha})
        # Reuse the exact effective unit inventory; collect_install_evidence
        # already verifies receipt-owned inodes against the live bytes.
        unit_receipt=tx.read_json(root/".install-units.json")
        overlay={(row["kind"],row["name"]):row for row in state.get("unit_repair",{}).get("files",[])}
        bases={"unit":services.SYSTEMD,"tmpfiles":services.TMPFILES_DIR}
        files=[]
        for prior in unit_receipt["files"]:
            key=prior["kind"],prior["name"]
            row=overlay.get(key,prior)
            path=bases[key[0]]/key[1]
            info,sha=services.checked_file(path)
            ident=upgrade.file_identity(info)
            if (ident["device"],ident["inode"],sha)!=(row["device"],row["inode"],row["sha256"]):
                raise tx.RecoveryRequired("uninstall effective unit differs")
            files.append({"path":str(path),"identity":ident,"sha256":sha,
                          "parent_identity":identity(tx.protected_dir(path.parent))})
        dirs=[]
        for row in unit_receipt["directories"]:
            path=bases[row["kind"]]/row["name"]
            ident=identity(tx.protected_dir(path))
            if (ident["device"],ident["inode"])!=(row["device"],row["inode"]):
                raise tx.RecoveryRequired("uninstall drop-in identity differs")
            expected={Path(item["path"]).name for item in files if Path(item["path"]).parent==path}
            if {child.name for child in path.iterdir()}!=expected:
                raise tx.RecoveryRequired("uninstall drop-in contains unknown files")
            dirs.append({"path":str(path),"identity":ident})
        site=nginx.NGINX_DIR/nginx.SITE
        info,sha=services.checked_file(site)
        site_receipt=tx.read_json(root/".install-nginx.json")
        if (info.st_dev,info.st_ino,sha)!=(site_receipt["device"],site_receipt["inode"],site_receipt["sha256"]):
            raise tx.RecoveryRequired("uninstall nginx site differs")
        # Bound the root inventory to canonical receipts and actual history.
        # Unknown root files must never be silently erased.
        expected_names={".install.lock",".install-host.json",".install-transaction.json",
                        ".install-packages.json",".install-units.json",".install-nginx.json",
                        ".install-tls.crt","current","releases"}
        if chain:
            expected_names.add(upgrade.RECEIPT)
            expected_names.update(upgrade.history_path(root,upgrade.digest(row)).name for row in chain[:-1])
        for row in chain:
            if row["execution"].get("package_transition"):
                upgrade.verify_transition_packages(root,row)
                directory=upgrade.package_transition_directory(root,row)
                if {p.name for p in tx.protected_dir(directory).iterdir()}!={".install-packages.json"}:
                    raise tx.RecoveryRequired("uninstall package receipt inventory differs")
                expected_names.add(directory.name)
        for name,(_,sha) in seals.items():
            archive=archived_release_seal_path(root,sha)
            if exists(archive):
                read_archived_release_seal(root,sha)
                expected_names.add(archive.name)
            elif name in retired:
                raise tx.RecoveryRequired("uninstall historical seal archive missing")
        if {p.name for p in root.iterdir()}!=expected_names:
            raise tx.RecoveryRequired("uninstall root inventory includes unknown or missing paths")
        root_rows=[]
        for name in sorted(expected_names-{"current","releases"}):
            path=root/name
            if path.is_dir() and not path.is_symlink():
                entry=path/".install-packages.json"
                root_rows.append({"name":name,"identity":identity(path),
                    "receipt_sha256":upgrade.digest(tx.read_json(entry)),"receipt_identity":identity(entry)})
            elif name.startswith(".install-release-seal-"):
                root_rows.append({"name":name,"identity":identity(path),"sha256":packages.digest(path)})
            elif name==".install.lock":
                root_rows.append({"name":name,"identity":identity(path)})
            elif name==".install-tls.crt":
                root_rows.append({"name":name,"identity":identity(path),"sha256":packages.digest(path)})
            else:
                root_rows.append({"name":name,"identity":identity(path),"receipt_sha256":upgrade.digest(tx.read_json(path))})
        keep=[str(ETC),str(STATE),str(recorded_log_path(base)),str(RUNTIME)]
        if self.dedicated:
            keep.extend((str(PGDATA),str(PGCONF)))
        plan={"schema_version":1,"operation":"uninstall_plan","status":"PLANNED","mode":original["mode"],
              "original":upgrade.release_identity(original["version"],original["artifact_sha256"]),
              "active_version":release.name,"active_artifact":active_identity,"retained_revision":retained_revision,
              "install_plan_sha256":original["plan_sha256"],
              "history_sha256":upgrade.digest(chain[-1]) if chain else None,
              "root":str(root),"root_identity":identity(root),"root_inventory":root_rows,
              "root_parent_identity":identity(tx.protected_dir(root.parent)),"current_identity":identity(root/"current"),
              "current":tx.current_target(root),"releases_parent_identity":parent_identity,"releases":release_rows,
              "unit_files":files,"unit_directories":dirs,
              "nginx_site":{"path":str(site),"identity":upgrade.file_identity(info),"sha256":site_receipt["sha256"],
                            "parent_identity":identity(tx.protected_dir(site.parent))},
              "retained_config":{"identity":state["config_identity"],"sha256":state["config_sha256"]},
              "retained_database":retained_database,
              "keep_paths":keep,"keep_database":True,"keep_os_packages":True,"keep_service_account":True,
              "purge":False,"requires_confirmation":"UNINSTALL"}
        if upgrade.read_chain(root,original)!=chain or tx.current_target(root)!="releases/"+release.name:
            raise tx.RecoveryRequired("uninstall lifecycle changed during planning")
        return {**plan,"uninstall_plan_sha256":upgrade.digest(plan)}

    def execute_uninstall(self, *, expected_plan_sha256, confirm, active_payload=None,
                          active_doc=None, active_workspace=None):
        """Internal keep-data uninstall, with durable evidence outside ROOT."""
        if confirm!="UNINSTALL":
            raise ValueError("UNINSTALL confirmation required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        with tx.exclusive(ROOT) as root:
            plan=self._plan_uninstall_locked(root,active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace)
            if plan["uninstall_plan_sha256"]!=expected_plan_sha256:
                raise tx.RecoveryRequired("approved uninstall plan changed")
            evidence=uninstall_evidence_dir(root)
            # Journal size must be admissible before any host change.
            row={"schema_version":1,"plan":plan,"phase":"STOPPING","removed":[],"intent":None}
            if len((json.dumps(row,sort_keys=True,indent=2)+"\n").encode())>60000:
                raise tx.RecoveryRequired("uninstall inventory exceeds journal limit")
            evidence.mkdir(mode=0o700)
            tx.sync_dir(root.parent)
            with tx.exclusive(evidence):
                tx.atomic_json(evidence/"receipt.json",row,replace=False)
                return self._continue_uninstall(evidence,row,initial=True)

    def _uninstall_receipt(self,evidence):
        row=tx.read_json(tx.protected_dir(evidence)/"receipt.json")
        plan=row["plan"]
        if (row.get("schema_version")!=1 or set(row)!={"schema_version","plan","phase","removed","intent"}
                or row["phase"] not in ("STOPPING","REMOVING","RELOADING","DETACHING","CLEANING","COMPLETE")
                or plan.get("root")!=str(ROOT) or plan.get("purge") is not False
                or plan.get("original")!=upgrade.release_identity(self.doc["version"],self.doc["artifact_sha256"])
                or plan.get("install_plan_sha256")!=plan_digest(self.plan)
                or upgrade.digest({k:v for k,v in plan.items() if k!="uninstall_plan_sha256"})!=plan["uninstall_plan_sha256"]
                or not isinstance(row["removed"],list) or len(set(row["removed"]))!=len(row["removed"])):
            raise tx.RecoveryRequired("uninstall receipt binding differs")
        ordered=[item["path"] for item in plan["unit_files"]+[plan["nginx_site"]]+plan["unit_directories"]]
        if (row["removed"]!=ordered[:len(row["removed"])] or
                row["intent"] is not None and (row["phase"]!="REMOVING"
                    or len(row["removed"])>=len(ordered) or row["intent"]!=ordered[len(row["removed"])])
                or row["phase"]=="STOPPING" and row["removed"]
                or row["phase"] in ("RELOADING","DETACHING","CLEANING","COMPLETE") and row["removed"]!=ordered):
            raise tx.RecoveryRequired("uninstall progress binding differs")
        return row

    def uninstall_status(self):
        """Internal receipt-bound observation, not an installed-health claim."""
        evidence=protected_uninstall_evidence(ROOT)
        with tx.exclusive(evidence):
            row=self._uninstall_receipt(evidence)
            return {"status":"UNINSTALLED" if row["phase"]=="COMPLETE" else "RECOVERY_REQUIRED",
                    "historical":True,"phase":row["phase"],"receipt_sha256":upgrade.digest(row),
                    "plan_sha256":row["plan"]["uninstall_plan_sha256"],
                    "keep_paths":row["plan"]["keep_paths"]}

    def reconcile_uninstall(self,*,expected_receipt_sha256,confirm):
        if confirm!="UNINSTALL":
            raise ValueError("UNINSTALL confirmation required")
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        evidence=protected_uninstall_evidence(ROOT)
        with tx.exclusive(evidence):
            row=self._uninstall_receipt(evidence)
            if upgrade.digest(row)!=expected_receipt_sha256:
                raise tx.RecoveryRequired("uninstall receipt changed")
            moved=evidence/"retained-root"
            selected=ROOT if exists(ROOT) else moved
            if not exists(selected) or not same_identity(selected,row["plan"]["root_identity"]):
                raise tx.RecoveryRequired("uninstall root identity differs")
            lock=next(item for item in row["plan"]["root_inventory"] if item["name"]==".install.lock")
            if not exists(selected/".install.lock") or not same_identity(selected/".install.lock",lock["identity"]):
                raise tx.RecoveryRequired("uninstall original lock identity differs")
            with tx.exclusive(selected):
                return self._continue_uninstall(evidence,row,initial=False)

    def _continue_uninstall(self,evidence,row,*,initial):
        plan=row["plan"]
        moved=evidence/"retained-root"
        def persist(phase=None,removed=None):
            if phase is not None: row["phase"]=phase
            if removed is not None: row["removed"]=removed
            tx.atomic_json(evidence/"receipt.json",row)
        def check_parent():
            if not same_identity(ROOT.parent,plan["root_parent_identity"]):
                raise tx.RecoveryRequired("uninstall root parent changed")
            protected_uninstall_evidence(ROOT)
        def check_file(item,*,allow_absent=False):
            path=Path(item["path"])
            if not same_identity(path.parent,item["parent_identity"]):
                raise tx.RecoveryRequired("uninstall file parent changed")
            if not exists(path):
                if allow_absent: return False
                raise tx.RecoveryRequired("uninstall owned file missing")
            info,sha=services.checked_file(path)
            if upgrade.file_identity(info)!=item["identity"] or sha!=item["sha256"]:
                raise tx.RecoveryRequired("uninstall file ownership changed")
            return True
        def check_root(path,*,cleaning=False,archiving=False):
            if not same_identity(path,plan["root_identity"]):
                raise tx.RecoveryRequired("uninstall root identity changed")
            expected={item["name"] for item in plan["root_inventory"]}|{"releases"}
            if not cleaning: expected.add("current")
            allowed=expected|({".install-release-seal-"+item["tree_sha256"]+".jsonl" for item in plan["releases"]} if cleaning or archiving else set())
            names={p.name for p in path.iterdir()}
            if not expected<=names or not names<=allowed:
                raise tx.RecoveryRequired("uninstall root inventory changed")
            for item in plan["root_inventory"]:
                entry=path/item["name"]
                if not same_identity(entry,item["identity"]):
                    raise tx.RecoveryRequired("uninstall root receipt identity changed")
                if "receipt_identity" in item:
                    inner=entry/".install-packages.json"
                    if ({p.name for p in entry.iterdir()}!={inner.name} or not same_identity(inner,item["receipt_identity"])
                            or upgrade.digest(tx.read_json(inner))!=item["receipt_sha256"]):
                        raise tx.RecoveryRequired("uninstall package receipt changed")
                elif "receipt_sha256" in item and upgrade.digest(tx.read_json(entry))!=item["receipt_sha256"]:
                    raise tx.RecoveryRequired("uninstall journal changed")
                elif "sha256" in item and packages.digest(entry)!=item["sha256"]:
                    raise tx.RecoveryRequired("uninstall protected evidence changed")
            parent=path/"releases"
            if not same_identity(parent,plan["releases_parent_identity"]):
                raise tx.RecoveryRequired("uninstall release parent changed")
            if not cleaning:
                if (tx.current_target(path)!=plan["current"] or identity(path/"current")!=plan["current_identity"]
                        or {p.name for p in parent.iterdir()}!={item["version"] for item in plan["releases"]}):
                    raise tx.RecoveryRequired("uninstall pointer or release inventory changed")
                for item in plan["releases"]:
                    release=parent/item["version"]
                    if not same_identity(release,item["identity"]) or prepare.sealed_tree_digest(release)!=item["tree_sha256"]:
                        raise tx.RecoveryRequired("uninstall release changed")
            else:
                allowed_releases={name for item in plan["releases"] for name in (item["version"],
                    ".retired-"+item["version"]+"-"+item["tree_sha256"])}
                if {p.name for p in parent.iterdir()}-allowed_releases:
                    raise tx.RecoveryRequired("uninstall cleanup contains foreign release")
        check_parent()
        if exists(ROOT) and exists(moved):
            raise tx.RecoveryRequired("uninstall root reappeared")
        files=plan["unit_files"]+[plan["nginx_site"]]
        directories=plan["unit_directories"]
        if row["phase"]=="STOPPING":
            check_root(ROOT)
            for item in files: check_file(item)
            if initial or not self.units.uninstall_stopped():
                # Explicit resume may stop still-active owned units only
                # after the canonical settled-enabled snapshot is admitted.
                self.units.maintenance_snapshot()
                if not self.units.quiesce_for_restore():
                    raise tx.RecoveryRequired("uninstall stop not verified")
                self.units.ctl("disable",services.TARGET)
            if not self.units.uninstall_stopped():
                raise tx.RecoveryRequired("uninstall stopped/disabled state not verified")
            persist("REMOVING")
        if row["phase"]=="REMOVING":
            check_root(ROOT)
            if not self.units.uninstall_stopped():
                raise tx.RecoveryRequired("uninstall runtime changed")
            # Check all remaining resources before each removal. Only an exact
            # durable intent can explain an absent file on explicit resume.
            intent=row["intent"]
            for item in files:
                key=item["path"]
                path=Path(key)
                if key in row["removed"]:
                    if exists(path): raise tx.RecoveryRequired("removed uninstall file reappeared")
                    continue
                check_file(item,allow_absent=key==intent)
            for item in directories:
                path=Path(item["path"])
                key=str(path)
                if key in row["removed"]:
                    if exists(path): raise tx.RecoveryRequired("removed uninstall directory reappeared")
                    continue
                if not exists(path) and key==intent:
                    continue
                if not same_identity(path,item["identity"]):
                    raise tx.RecoveryRequired("uninstall drop-in changed")
                allowed={Path(f["path"]).name for f in files if Path(f["path"]).parent==path
                         and f["path"] not in row["removed"] and not (f["path"]==intent and not exists(Path(intent)))}
                if {p.name for p in path.iterdir()}!=allowed:
                    raise tx.RecoveryRequired("uninstall drop-in contains unknown files")
            for item in files+directories:
                key=item["path"]
                if key in row["removed"]: continue
                path=Path(key)
                prior_intent=row["intent"]==key
                if not exists(path) and not prior_intent:
                    raise tx.RecoveryRequired("uninstall target vanished without intent")
                row["intent"]=key
                persist()
                if exists(path):
                    if item in files:
                        check_file(item)
                        path.unlink()
                    else:
                        if not same_identity(path,item["identity"]):
                            raise tx.RecoveryRequired("uninstall drop-in changed")
                        path.rmdir()
                tx.sync_dir(path.parent)
                if exists(path):
                    raise tx.RecoveryRequired("uninstall removal not verified")
                row["intent"]=None
                persist(removed=[*row["removed"],key])
            persist("RELOADING")
        if row["phase"]=="RELOADING":
            if any(exists(Path(item["path"])) for item in files+directories):
                raise tx.RecoveryRequired("uninstall removed resource reappeared")
            self.units.ctl("daemon-reload")
            if not self.units.uninstall_unloaded():
                raise tx.RecoveryRequired("uninstall unit removal not verified")
            if not nginx.config_valid(command("/usr/sbin/nginx","-t")):
                raise tx.RecoveryRequired("uninstall nginx configuration invalid")
            self.checked("/usr/bin/systemctl","reload","nginx",timeout=120)
            if self.checked("/usr/bin/systemctl","is-active","nginx")!="active":
                raise tx.RecoveryRequired("uninstall nginx reload not verified")
            persist("DETACHING")
        if row["phase"]=="DETACHING":
            if not self.units.uninstall_unloaded() or any(exists(Path(item["path"])) for item in files+directories):
                raise tx.RecoveryRequired("uninstall removal postconditions changed")
            if exists(ROOT):
                check_root(ROOT)
                require_unmounted_tree(ROOT)
                # Preserve original receipts in a protected sibling, not in
                # service-owned data. Never recursively remove the root.
                tx.rename_noreplace(ROOT,moved)
                tx.sync_dir(ROOT.parent)
                tx.sync_dir(evidence)
            check_root(moved)
            persist("CLEANING")
        if row["phase"]=="CLEANING":
            if exists(ROOT) or not self.units.uninstall_unloaded():
                raise tx.RecoveryRequired("uninstall runtime or root reappeared")
            if exists(moved/"current"):
                check_root(moved,archiving=True)
                for item in plan["releases"]:
                    archive_release_seal(moved,moved/"releases"/item["version"],
                        expected_identity=item["identity"],sha256=item["tree_sha256"])
                if not tx.switch_current(moved,expected=plan["current"],target=None):
                    raise tx.RecoveryRequired("uninstall pointer removal not verified")
            check_root(moved,cleaning=True)
            for item in plan["releases"]:
                self._remove_retired_release(moved,item,parent_identity=plan["releases_parent_identity"])
            if list((moved/"releases").iterdir()):
                raise tx.RecoveryRequired("uninstall release cleanup incomplete")
            for item in plan["releases"]:
                read_archived_release_seal(moved,item["tree_sha256"])
            persist("COMPLETE")
        check_parent()
        if (exists(ROOT) or not self.units.uninstall_unloaded() or
                any(exists(Path(item["path"])) for item in files+directories)):
            raise tx.RecoveryRequired("uninstall completion postconditions changed")
        check_root(moved,cleaning=True)
        if list((moved/"releases").iterdir()):
            raise tx.RecoveryRequired("uninstall completed release reappeared")
        for item in plan["releases"]:
            read_archived_release_seal(moved,item["tree_sha256"])
        return {"status":"UNINSTALLED","receipt_sha256":upgrade.digest(row),
                "keep_paths":plan["keep_paths"],"evidence":str(evidence)}

    def plan_purge(self):
        from install_purge import Purge
        return Purge(self).plan()

    def execute_purge(self,*,expected_plan_sha256,confirm_purge,writers_quiesced=False):
        from install_purge import Purge
        return Purge(self).execute(expected_plan_sha256=expected_plan_sha256,
            confirm_purge=confirm_purge,writers_quiesced=writers_quiesced)

    def purge_status(self):
        from install_purge import Purge
        return Purge(self).status()

    def reconcile_purge(self,*,expected_receipt_sha256,confirm_purge,writers_quiesced=False):
        from install_purge import Purge
        return Purge(self).reconcile(expected_receipt_sha256=expected_receipt_sha256,
            confirm_purge=confirm_purge,writers_quiesced=writers_quiesced)

    def retained_database_identity(self,release):
        """Read-only database instance binding; volatile session counts excluded."""
        if self.dedicated:
            observed=database.dedicated_restore_identity(socket_dir=Path("/run/postgresql"),
                data_directory=PGDATA,port=self.plan["pg_port"],administrator="postgres")
            return {"mode":"dedicated","system_identifier":observed["system_identifier"],
                    "database_oid":observed["database_oid"],"port":observed["port"],
                    "data_directory":observed["data_directory"]}
        url=database.read_config(release,self.config)["DATABASE_URL"]
        if url!=self.database_url:
            raise tx.RecoveryRequired("retained external endpoint differs")
        return {"mode":"external",**backup.external_rollback_identity(url)}

    def plan_retained_reinstall(self,*,active_payload=None,active_doc=None,active_workspace=None):
        """Observation only: exact active artifact and retained resource admission."""
        tx.protected_dir(self.payload)
        prepare.verifier.verify_inventory(self.payload)
        evidence=protected_uninstall_evidence(ROOT)
        with tx.exclusive(evidence):
            return self._plan_retained_reinstall_locked(evidence,active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace)

    def _plan_retained_reinstall_locked(self,evidence,*,active_payload=None,active_doc=None,active_workspace=None):
        from install_purge import Purge, RECEIPT, account_state, require_idle_account
        if exists(evidence/RECEIPT):
            raise tx.RecoveryRequired("purge already recorded; retained reinstall refused")
        uninstall,base=Purge(self)._context(evidence)
        prior=uninstall["plan"]
        active=prior.get("active_artifact")
        revision=prior.get("retained_revision")
        if not isinstance(active,dict) or not isinstance(revision,str) or not revision:
            raise tx.RecoveryRequired("retained artifact and revision binding unavailable")
        if active==prior["original"]:
            if any(v is not None for v in (active_payload,active_doc,active_workspace)):
                raise tx.RecoveryRequired("unexpected retained active bundle")
            payload,workspace=self.payload,self.workspace
        else:
            if (active_payload is None or active_doc is None or active_workspace is None
                    or upgrade.release_identity(active_doc["version"],active_doc["artifact_sha256"])!=active):
                raise tx.RecoveryRequired("exact retained active bundle required")
            payload,workspace=active_payload,active_workspace
        payload_sha=verified_payload_digest(payload)
        # Signed artifact identity is checked by the caller. Verify the
        # extracted payload against the historical candidate evidence too.
        moved=evidence/"retained-root"
        original=tx.read_json(moved/".install-transaction.json")
        chain=upgrade.read_chain(moved,original)
        if (upgrade.digest(chain[-1]) if chain else None)!=prior["history_sha256"]:
            raise tx.RecoveryRequired("retained release history differs")
        if chain:
            final=original
            for row in chain:
                final=upgrade.terminal_source(final,row)
            if upgrade.release_identity(final["version"],final["artifact_sha256"])!=active:
                raise tx.RecoveryRequired("retained active artifact differs")
        if active!=prior["original"]:
            matches=[row for row in chain if row["candidate"]==active and row["status"]=="COMMITTED"]
            if not matches or any(row.get("candidate_payload_sha256")!=payload_sha for row in matches):
                raise tx.RecoveryRequired("retained active payload differs")
        uid,gid=base["service_uid"],base["service_gid"]
        expected={"user":{"uid":uid,"gid":gid,"home":str(STATE),"shell":"/usr/sbin/nologin"},"group":gid}
        if (base["account"]!="CREATED" or uid<=0 or gid<=0 or account_state()!=expected):
            raise tx.RecoveryRequired("retained service account differs")
        require_idle_account(uid,gid)
        log_path=recorded_log_path(base)
        for name,item in base["directories"].items():
            path=Path(name)
            if path==ROOT/"releases":
                continue
            if (not any(path==parent or parent in path.parents for parent in (ETC,STATE,log_path))
                    or item["status"]!="CREATED" or not same_identity(path,item["identity"])):
                raise tx.RecoveryRequired("retained directory identity differs")
        config=prior["retained_config"]
        if not same_identity(self.config,config["identity"]) or packages.digest(self.config)!=config["sha256"]:
            raise tx.RecoveryRequired("retained configuration differs")
        base=live_tls_state(base)
        for path,key in ((STATE/"install-state.json","state_file"),
                         (STATE/"tls/server.crt","tls_server_crt"),(STATE/"tls/server.key","tls_server_key")):
            ident=base[key] if key=="state_file" else base[key]["identity"]
            sha=base["projection_sha256"] if key=="state_file" else base[key]["sha256"]
            if not same_identity(path,ident) or packages.digest(path)!=sha:
                raise tx.RecoveryRequired("retained state or TLS differs")
        if self.dedicated:
            if (base["cluster"]!="BOOTSTRAPPED" or not same_identity(PGDATA,base["pgdata_identity"])
                    or not same_identity(PGCONF,base["pgconf_identity"])):
                raise tx.RecoveryRequired("retained dedicated cluster differs")
            rows=self.cluster_state()
            if (len(rows)!=1 or int(rows[0]["port"])!=self.plan["pg_port"]
                    or rows[0].get("pgdata")!=str(PGDATA) or rows[0].get("running") is not True):
                raise tx.RecoveryRequired("retained dedicated cluster not active")
        elif base.get("external_admitted") is not True:
            raise tx.RecoveryRequired("retained external database admission missing")
        url=database.read_config(payload/"release",self.config)["DATABASE_URL"]
        if not self.dedicated and url!=self.database_url:
            raise tx.RecoveryRequired("retained external endpoint differs")
        database_identity=prior.get("retained_database")
        if not database_identity or self.retained_database_identity(payload/"release")!=database_identity:
            raise tx.RecoveryRequired("retained database instance identity unavailable or changed")
        backup.verify_restored_revision(backup.connection_env(url),revision)
        backup.require_no_other_sessions(url)
        if packages.planner.plan(payload/"debs",workspace,mode=self.plan["mode"])["install_actions"]:
            raise tx.RecoveryRequired("retained package closure differs")
        plan={"schema_version":1,"status":"PLANNED","operation":"retained_reinstall_plan",
              "original":prior["original"],"active":active,"payload_sha256":payload_sha,
              "uninstall_receipt_sha256":upgrade.digest(uninstall),"revision":revision,
              "configuration":config,"database_identity":database_identity,"mode":self.plan["mode"],"keep_paths":prior["keep_paths"],
              "no_fresh_database":True,"no_seed":True,"no_secret_rotation":True,
              "execution_authorized":False}
        return {**plan,"reinstall_plan_sha256":upgrade.digest(plan)}

    def stage_retained_reinstall(self,*,expected_plan_sha256,confirm,writers_quiesced=False,
                                 active_payload=None,active_doc=None,active_workspace=None,active_trust=None):
        from install_reinstall import RetainedStage
        return RetainedStage(self).stage(expected_plan_sha256=expected_plan_sha256,confirm=confirm,
            writers_quiesced=writers_quiesced,active_payload=active_payload,active_doc=active_doc,
            active_workspace=active_workspace,active_trust=active_trust)

    def retained_reinstall_status(self):
        from install_reinstall import RetainedActivation
        return RetainedActivation(self).status()

    def reconcile_retained_stage(self,*,expected_receipt_sha256,confirm,writers_quiesced=False,
                                 active_payload=None,active_doc=None,active_workspace=None):
        from install_reinstall import RetainedStage
        return RetainedStage(self).reconcile(expected_receipt_sha256=expected_receipt_sha256,confirm=confirm,
            writers_quiesced=writers_quiesced,active_payload=active_payload,active_doc=active_doc,
            active_workspace=active_workspace)

    def activate_retained_reinstall(self,*,expected_receipt_sha256,confirm,writers_quiesced=False,
                                    active_payload=None,active_doc=None,active_workspace=None,active_trust=None,
                                    reconcile=False):
        from install_reinstall import RetainedActivation
        return RetainedActivation(self).execute(expected_receipt_sha256=expected_receipt_sha256,
            confirm=confirm,writers_quiesced=writers_quiesced,active_payload=active_payload,
            active_doc=active_doc,active_workspace=active_workspace,active_trust=active_trust,reconcile=reconcile)

    def archive_completed_purge(self,*,expected_receipt_sha256,confirm):
        from install_purge import Purge
        return Purge(self).archive_completed(expected_receipt_sha256=expected_receipt_sha256,confirm=confirm)

    def upgrade_version_history(self):
        """Historical version/receipt inventory; not an effect or health authorization."""
        with tx.exclusive(ROOT) as root:
            original=_committed_install_record_locked(root,STATE,allow_upgrade=True)
            if (original["version"]!=self.doc["version"] or original["artifact_sha256"]!=self.doc["artifact_sha256"]
                    or original["plan_sha256"]!=plan_digest(self.plan) or original["mode"]!=self.plan["mode"]):
                raise tx.RecoveryRequired("upgrade history original identity differs")
            chain=upgrade.read_chain(root,original)
            versions=upgrade.committed_versions(original,chain)
            retired=upgrade.retired_releases(original,chain)
            available=[v for v in versions if v["version"] not in retired]
            return {"versions":versions,"retention":upgrade.retained_releases(available[0],available),
                    "retired":list(retired.values()),
                    "latest_status":chain[-1]["status"] if chain else None,
                    "receipt_count":len(chain)}

    def active_upgrade_record(self):
        """Read back the committed active release, without rewriting install history."""
        with tx.exclusive(ROOT) as root:
            _, row, _, history = self._active_lifecycle_locked(root)
            if row is None:
                raise tx.RecoveryRequired("active upgrade not committed")
            self.collect_install_evidence(transition=row,**({"history":history} if history else {}))
            candidate=root/"releases"/row["candidate"]["version"]
            if (database.migration_check(candidate,self.config,fresh=False)["repo_heads"]!=[row["candidate_head"]]
                    or self.reinstall_health() is not True):
                raise tx.RecoveryRequired("active upgrade health differs")
            return row["execution"]["active"]


class McpCapableFreshHost(FreshHost):
    """Internal strict signed first-install backend, initially BASE only.

    Not used by the public operator or base lifecycle dispatch. Explicit
    confirmation binds the fresh plan; optional schema/configuration and
    activation remain separate operations. Recovery is compensation only.
    """
    def __init__(self, payload, workspace, doc, plan, trust, *, database_url=None):
        self._initialize_mcp(payload, workspace, doc, plan, trust, database_url=database_url)
        self._committed_attachment = False
        if any(exists(path) for path in (ROOT / ".install-mcp-config.json",
                   ROOT / ".install-mcp-dropin.json", ROOT / ".install-mcp-transition.json",
                   ETC / "native-mcp.json")):
            raise tx.RecoveryRequired("existing MCP operation requires reconciliation")

    def _initialize_mcp(self, payload, workspace, doc, plan, trust, *, database_url):
        from copy import deepcopy
        if os.geteuid() != 0:
            raise ValueError("host backend requires root")
        from install_mcp_admission import https_issuer
        self.profile = prepare.verifier.runtime_profile(payload)
        if self.profile.get("runtime_profile") != "mcp":
            raise tx.RecoveryRequired("strict MCP-capable artifact required")
        prepare.verifier.require_profile_binding(self.profile, doc)
        prepare.verifier.require_profile_binding(self.profile, plan)
        https_issuer(plan)
        self._initialize(payload, workspace, deepcopy(doc), deepcopy(plan), dict(trust),
                         database_url=database_url)

    @classmethod
    def attach_committed(cls, payload, workspace, doc, plan, trust, *, database_url=None):
        """Reopen the original authenticated backend after a process exit."""
        backend = cls.__new__(cls)
        backend._initialize_mcp(payload, workspace, doc, plan, trust, database_url=database_url)
        backend._committed_attachment = True
        backend._reauthenticate()
        with tx.exclusive(ROOT) as root:
            record = _committed_install_record_locked(root, STATE, allow_upgrade=True)
            state = backend.read()
            if (record["version"] != doc["version"] or record["artifact_sha256"] != doc["artifact_sha256"]
                    or record["plan_sha256"] != plan_digest(plan)
                    or state["install_plan"] != plan
                    or committed_mcp_preparation(record, state) is None):
                raise tx.RecoveryRequired("MCP committed attachment identity differs")
        return backend

    def initial_runtime_profile(self):
        return dict(self.profile)

    def _reauthenticate(self):
        # Independently re-extract the signed artifact before any host
        # effect; matching mutable inventory files alone are insufficient.
        tx.protected_dir(self.workspace)
        with tempfile.TemporaryDirectory(prefix=".mcp-initial-verify-", dir=self.workspace) as tmp:
            verified = Path(tmp) / "payload"
            try:
                doc = prepare.verifier.verify(out=verified, **self.trust)
            except (ValueError, OSError, subprocess.SubprocessError):
                raise tx.RecoveryRequired("MCP initial signature or artifact verification refused") from None
            if (doc != self.doc or verified_payload_digest(verified) != verified_payload_digest(self.payload)
                    or prepare.verifier.runtime_profile(self.payload) != self.profile):
                raise tx.RecoveryRequired("MCP initial authenticated payload differs")

    def _fresh_plan(self):
        spec = importlib.util.spec_from_file_location("mcp_initial_plan", HERE / "install-plan.py")
        planner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(planner)
        return planner.fresh_host_plan(self.payload, self.workspace, http=self.plan["http_port"],
            https=self.plan["https_port"], pg=self.plan["pg_port"], server_name=self.plan["server_name"],
            mode=self.plan["mode"])

    def execute(self, *, confirm, expected_plan_sha256):
        if self._committed_attachment:
            raise tx.RecoveryRequired("committed attachment cannot install")
        if confirm != "INSTALL_MCP_CAPABLE_BASE" or expected_plan_sha256 != plan_digest(self.plan):
            raise ValueError("explicit MCP-capable base installation confirmation required")
        self._reauthenticate()
        if self._fresh_plan() != self.plan:
            raise tx.RecoveryRequired("MCP-capable fresh host plan changed")
        return super().execute()

    def recover(self, *, confirm, expected_plan_sha256):
        if self._committed_attachment:
            raise tx.RecoveryRequired("committed attachment cannot recover initial install")
        if confirm != "RECOVER_MCP_CAPABLE_BASE" or expected_plan_sha256 != plan_digest(self.plan):
            raise ValueError("explicit MCP-capable base recovery confirmation required")
        self._reauthenticate()
        if interrupted_install_plan(ROOT, self.doc) != self.plan:
            raise tx.RecoveryRequired("MCP-capable interrupted install plan differs")
        return super().recover()

    def _mcp_release_request_locked(self, candidate_payload, candidate_doc, *, operator_config,
                                    expected_revision, pending_stage=None):
        import install_mcp_release as lifecycle
        original = _committed_install_record_locked(ROOT, STATE)
        if tx.read_json(ROOT / ".install-transaction.json")["operation"] != "install":
            raise tx.RecoveryRequired("retained MCP epoch requires independent admission")
        if (original["version"] != self.doc["version"] or original["artifact_sha256"] != self.doc["artifact_sha256"]
                or original["plan_sha256"] != plan_digest(self.plan)):
            raise tx.RecoveryRequired("MCP release origin differs")
        selected = native_mcp_host(self.payload, self.doc, self.plan, operator_config=operator_config,
            expected_revision=expected_revision, pending_stage=pending_stage)
        source = lifecycle.source_snapshot(selected)
        prepare.verifier.require_profile_binding(prepare.verifier.runtime_profile(candidate_payload), candidate_doc)
        return original, lifecycle.request(source, candidate_doc,
            candidate_payload_sha256=verified_payload_digest(candidate_payload))

    def plan_mcp_upgrade(self, candidate_payload, candidate_doc, *, operator_config, expected_revision):
        self._reauthenticate()
        with tx.exclusive(ROOT):
            return self._mcp_release_request_locked(candidate_payload, candidate_doc,
                operator_config=operator_config, expected_revision=expected_revision)[1]

    def _reauthenticate_mcp_candidate(self, candidate_payload, candidate_doc, candidate_trust, workspace):
        self._reauthenticate()
        tx.protected_dir(workspace)
        with tempfile.TemporaryDirectory(prefix=".mcp-upgrade-verify-", dir=workspace) as tmp:
            verified = Path(tmp) / "payload"
            doc = prepare.verifier.verify(out=verified, **candidate_trust)
            if doc != candidate_doc or verified_payload_digest(verified) != verified_payload_digest(candidate_payload):
                raise tx.RecoveryRequired("MCP candidate authenticated payload differs")

    def prepare_mcp_upgrade(self, candidate_payload, candidate_doc, candidate_trust, workspace, *,
                            operator_config, expected_revision, confirm, expected_plan_sha256):
        """Private first candidate stage, no activation or schema writes."""
        import install_mcp_release as lifecycle
        self._reauthenticate_mcp_candidate(candidate_payload, candidate_doc, candidate_trust, workspace)
        with tx.exclusive(ROOT) as root:
            original, plan = self._mcp_release_request_locked(candidate_payload, candidate_doc,
                operator_config=operator_config, expected_revision=expected_revision)
            candidate = root / "releases" / candidate_doc["version"]
            self.verify_directory(root / "releases")
            if exists(candidate):
                raise tx.RecoveryRequired("MCP candidate path already exists")
            def source(pending):
                record, observed = self._mcp_release_request_locked(candidate_payload, candidate_doc,
                    operator_config=operator_config, expected_revision=expected_revision, pending_stage=pending)
                if record != original or observed != plan:
                    raise tx.RecoveryRequired("MCP release request changed")
                return observed["source"]
            def stage_candidate():
                result = prepare.prepare_candidate(candidate, candidate_payload, candidate_doc, **candidate_trust)
                candidate_plan = {**self.plan, **prepare.verifier.profile_evidence(candidate_doc)}
                preparation = {"status":"PREPARED", "phase":"complete", "installation_authorized":False,
                    **{key:candidate_doc[key] for key in ("version","artifact_sha256","manifest_sha256")}, **result}
                validate_mcp_initial_preparation(preparation, candidate_doc, candidate_plan,
                    release=candidate, tree=prepare.sealed_tree_digest(candidate),
                    payload_digest=verified_payload_digest(candidate_payload))
                inputs = self._upgrade_candidate_inputs(candidate, candidate_doc, candidate_payload, workspace)
                self._verify_mcp_overlay_compatibility(candidate)
                evidence = admit_prepared_mcp(candidate, candidate_payload, candidate_doc, candidate_plan, preparation,
                    config=self.config, operator_config=operator_config, expected_revision=expected_revision)
                proof = lifecycle.compatibility(plan, evidence, preparation, inputs,
                    source_schema=packages.digest(self.release / lifecycle.SCHEMA),
                    candidate_schema=packages.digest(candidate / lifecycle.SCHEMA))
                return inputs, proof
            return lifecycle.stage(root, original, candidate_doc, plan, expected_plan_sha256=expected_plan_sha256,
                confirm=confirm, observe_source=source, prepare_candidate=stage_candidate)

    def verify_mcp_upgrade_prepared(self, candidate_payload, candidate_doc, candidate_trust, workspace, *,
                                    operator_config, expected_revision, expected_receipt_sha256):
        """Read-only re-admission, never replay a failed stage."""
        import install_mcp_release as lifecycle
        self._reauthenticate_mcp_candidate(candidate_payload, candidate_doc, candidate_trust, workspace)
        with tx.exclusive(ROOT) as root:
            return self._verify_mcp_upgrade_locked(root, candidate_payload, candidate_doc, workspace,
                operator_config=operator_config, expected_revision=expected_revision,
                expected_receipt_sha256=expected_receipt_sha256)

    def _verify_mcp_upgrade_locked(self, root, candidate_payload, candidate_doc, workspace, *,
                                   operator_config, expected_revision, expected_receipt_sha256):
        import install_mcp_release as lifecycle
        original = _committed_install_record_locked(root, STATE)
        row = upgrade.read(root, original)
        if (upgrade.digest(row) != expected_receipt_sha256 or "mcp_compatibility" not in row
                or row["status"] != "PREPARED" or row["phase"] != "STAGED"):
            raise tx.RecoveryRequired("MCP candidate prepared receipt differs")
        proof = lifecycle.validate_staged(row)
        _, plan = self._mcp_release_request_locked(candidate_payload, candidate_doc,
            operator_config=operator_config, expected_revision=expected_revision, pending_stage=row)
        if plan != proof["request"]:
            raise tx.RecoveryRequired("MCP candidate source admission changed")
        candidate = root / "releases" / row["candidate"]["version"]
        if (not same_identity(candidate, row["candidate_identity"])
                or prepare.sealed_tree_digest(candidate) != row["candidate_tree_sha256"]):
            raise tx.RecoveryRequired("MCP staged candidate seal differs")
        candidate_plan = {**self.plan, **prepare.verifier.profile_evidence(candidate_doc)}
        preparation = proof["candidate_preparation"]
        validate_mcp_initial_preparation(preparation, candidate_doc, candidate_plan,
            release=candidate, tree=row["candidate_tree_sha256"],
            payload_digest=verified_payload_digest(candidate_payload))
        inputs = self._upgrade_candidate_inputs(candidate, candidate_doc, candidate_payload, workspace)
        self._verify_mcp_overlay_compatibility(candidate)
        evidence = admit_prepared_mcp(candidate, candidate_payload, candidate_doc, candidate_plan, preparation,
            config=self.config, operator_config=operator_config, expected_revision=expected_revision)
        observed = lifecycle.compatibility(plan, evidence, preparation, inputs,
            source_schema=packages.digest(self.release / lifecycle.SCHEMA),
            candidate_schema=packages.digest(candidate / lifecycle.SCHEMA))
        if (observed != proof or self._mcp_release_request_locked(candidate_payload, candidate_doc,
                operator_config=operator_config, expected_revision=expected_revision, pending_stage=row)[1] != plan):
            raise tx.RecoveryRequired("MCP candidate compatibility evidence changed")
        return upgrade.verify_prepared(root, original, candidate=row["candidate"], **inputs)

    def _verify_mcp_overlay_compatibility(self, candidate):
        if upgrade.unit_transition(self.release, candidate, dedicated=self.dedicated, with_mcp=True):
            raise tx.RecoveryRequired("MCP release optional unit bytes differ")

    def _mcp_switch_observation_locked(self, row, candidate_payload, candidate_doc, *, operator_config, expected_revision):
        """Re-admit both sealed runtimes without trusting the current pointer."""
        import install_mcp_release as lifecycle
        import install_mcp_resources as resources
        import install_mcp_transition as profile
        original = _committed_install_record_locked(ROOT, STATE, allow_upgrade=True)
        state = self.read()
        if (row["source"] != upgrade.release_identity(original["version"], original["artifact_sha256"])
                or upgrade.read_chain(ROOT, original) != [row]
                or state.get("migration_verified") is not True or state.get("health_verified") is not True
                or state.get("nginx_activation") != "ACTIVE"):
            raise tx.RecoveryRequired("MCP switch original history differs")
        verify_mcp_original_resources(state, config=self.config, dedicated=self.dedicated)
        original_preparation = committed_mcp_preparation(original, state)
        candidate = ROOT / "releases" / row["candidate"]["version"]
        if (not same_identity(self.release, state["release_identity"])
                or not same_identity(candidate, row["candidate_identity"])
                or prepare.sealed_tree_digest(candidate) != row["candidate_tree_sha256"]):
            raise tx.RecoveryRequired("MCP switch release identity differs")
        candidate_plan = {**self.plan, **prepare.verifier.profile_evidence(candidate_doc)}
        proof = lifecycle.validate_staged(row)
        source = admit_prepared_mcp(self.release, self.payload, self.doc, self.plan, original_preparation,
            config=self.config, operator_config=operator_config, expected_revision=expected_revision)
        target = admit_prepared_mcp(candidate, candidate_payload, candidate_doc, candidate_plan,
            proof["candidate_preparation"], config=self.config, operator_config=operator_config,
            expected_revision=expected_revision)
        if (source != row["mcp_request"]["source"]["admission"] or target != proof["candidate_admission"]
                or packages.digest(self.release / lifecycle.SCHEMA) != proof["schema_sql_sha256"]
                or packages.digest(candidate / lifecycle.SCHEMA) != proof["schema_sql_sha256"]):
            raise tx.RecoveryRequired("MCP switch admission differs")
        self._verify_mcp_overlay_compatibility(candidate)
        options = dict(directory_identity=state["directories"][str(ETC)]["identity"],
            service_gid=state["service_gid"], dedicated=self.dedicated, systemd=services.SYSTEMD,
            tmpfiles=services.TMPFILES_DIR, replacements=state.get("unit_repair", {}).get("files", []))
        config = resources.inspect(ETC, ROOT, source, directory_identity=options["directory_identity"],
            service_gid=options["service_gid"])
        projection = resources.dropin_projection(self.release, ETC, ROOT, source, enabled=False, **options)
        if upgrade.digest(projection) != row["mcp_request"]["source"]["resources_sha256"]:
            raise tx.RecoveryRequired("MCP switch original resource projection differs")
        if tx.current_target(ROOT) not in ("releases/"+self.release.name, "releases/"+candidate.name):
            raise tx.RecoveryRequired("MCP switch current pointer differs")
        version = tx.current_target(ROOT).split("/")[-1]
        states = self.units.maintenance_snapshot()
        active = {services.API, services.SCHEDULER, services.TARGET}
        running = all(states[k] == "active" for k in active)
        if not running and any(v != "inactive" for v in states.values()):
            raise tx.RecoveryRequired("MCP switch runtime partially stopped")
        if states[services.MIGRATE] != "inactive":
            raise tx.RecoveryRequired("MCP switch migration unit active")
        # Fingerprint through the same restricted service account, after exact
        # read-only candidate admission. Never return raw rows or token data.
        values = database.read_config(self.release, self.config)
        command = ["-m", "app.native_mcp.grant_fingerprint", "--catalog", source["catalog"],
                   "--role", source["role"], "--revision", source["revision"],
                   "--database-oid", str(source["database_oid"])]
        evidence = database.app_command(self.release, self.config, command,
            expected_values=values, timeout=90)
        if evidence.returncode or len(evidence.stdout) > 256:
            raise tx.RecoveryRequired("MCP grant fingerprint unavailable")
        fingerprint = json.loads(evidence.stdout)
        if set(fingerprint) != {"grant_state_sha256"} or not tx.DIGEST.fullmatch(fingerprint["grant_state_sha256"]):
            raise tx.RecoveryRequired("MCP grant fingerprint differs")
        from install_mcp_admission import https_issuer
        health = nginx.verify_profile_https(port=nginx.live_https_port(self.plan), server_name=self.plan["server_name"],
            cert=ROOT / ".install-tls.crt", issuer=https_issuer(self.plan), enabled=False,
            pins=loopback_pins(state)) if running else False
        # Do not rebind or modify any original configuration/ownership receipt.
        owned = {"product_config_identity": state["config_identity"], "product_config_sha256": state["config_sha256"],
                 "base_unit_receipt": tx.read_json(ROOT / ".install-units.json"),
                 "nginx_receipt": tx.read_json(ROOT / ".install-nginx.json"),
                 "mcp_configuration_receipt": config, "base_projection": projection}
        return {"version":version, "running":running, "health":health,
                "source_admission":source, "candidate_admission":target,
                "configuration_receipt_sha256":upgrade.digest(config),
                "profile_history_sha256":upgrade.digest(profile.read_chain(ROOT)),
                "owned_resources_sha256":upgrade.digest(owned), **fingerprint}

    def switch_mcp_release(self, candidate_payload, candidate_doc, candidate_trust, workspace, *,
                           operator_config, expected_revision, expected_receipt_sha256, confirm):
        """Private version switch; no public dispatch or migration/restore."""
        import install_mcp_switch as lifecycle
        self._reauthenticate_mcp_candidate(candidate_payload, candidate_doc, candidate_trust, workspace)
        with tx.exclusive(ROOT) as root:
            original = _committed_install_record_locked(root, STATE)
            prepared = self._verify_mcp_upgrade_locked(root, candidate_payload, candidate_doc, workspace,
                operator_config=operator_config, expected_revision=expected_revision,
                expected_receipt_sha256=expected_receipt_sha256)
            def observe():
                return self._mcp_switch_observation_locked(upgrade.read(root, original), candidate_payload, candidate_doc,
                    operator_config=operator_config, expected_revision=expected_revision)
            return lifecycle.execute(root, original, prepared, confirm=confirm,
                expected_receipt_sha256=expected_receipt_sha256, admit=lambda: prepared, observe=observe,
                quiesce=self.units.quiesce_for_restore, activate=self.units.resume_after_restore)

    def recover_mcp_release(self, candidate_payload, candidate_doc, candidate_trust, workspace, *,
                            operator_config, expected_revision, expected_receipt_sha256, confirm):
        import install_mcp_switch as lifecycle
        self._reauthenticate_mcp_candidate(candidate_payload, candidate_doc, candidate_trust, workspace)
        with tx.exclusive(ROOT) as root:
            original = _committed_install_record_locked(root, STATE, allow_upgrade=True)
            def observe():
                return self._mcp_switch_observation_locked(upgrade.read(root, original), candidate_payload, candidate_doc,
                    operator_config=operator_config, expected_revision=expected_revision)
            action = lifecycle.reverse if confirm == "REVERSE_INTERRUPTED_MCP_RELEASE" else lifecycle.complete
            def admit(row):
                # All static and catalog checks are performed by observation,
                # including on stopped runtime. Bind the requested row first.
                return upgrade.read(root, original) == row and observe()["source_admission"] == row["mcp_request"]["source"]["admission"]
            return action(root, original, confirm=confirm, expected_receipt_sha256=expected_receipt_sha256,
                admit=admit, observe=observe,
                quiesce=self.units.quiesce_for_restore, activate=self.units.resume_after_restore)

    def mcp_release_status(self, candidate_payload, candidate_doc, candidate_trust, workspace, *,
                           operator_config, expected_revision, expected_receipt_sha256):
        """Read-only effective release/ownership projection after a switch."""
        import install_mcp_switch as lifecycle
        self._reauthenticate_mcp_candidate(candidate_payload, candidate_doc, candidate_trust, workspace)
        with tx.exclusive(ROOT) as root:
            original = _committed_install_record_locked(root, STATE, allow_upgrade=True)
            row = upgrade.read(root, original)
            if upgrade.digest(row) != expected_receipt_sha256:
                raise tx.RecoveryRequired("MCP terminal receipt differs")
            binding = lifecycle.terminal_binding(row)
            observed = self._mcp_switch_observation_locked(row, candidate_payload, candidate_doc,
                operator_config=operator_config, expected_revision=expected_revision)
            lifecycle.validate_observation(row, observed, version=binding["active"]["version"],
                running=True, baseline=row["execution"]["baseline"])
            return binding

    def prepare_upgrade(self, *args, **kwargs):
        raise tx.RecoveryRequired("use explicit MCP release preparation")

    def execute_prepared_upgrade(self, *args, **kwargs):
        raise tx.RecoveryRequired("MCP cross-release activation not qualified")

    def execute_rollback(self, *args, **kwargs):
        raise tx.RecoveryRequired("MCP rollback must preserve live grant and revocation state")

    def restore_installed(self, *args, **kwargs):
        raise tx.RecoveryRequired("MCP restore requires grant-preserving recovery admission")

    def stage_retained_reinstall(self, *args, **kwargs):
        raise tx.RecoveryRequired("MCP retained reinstall requires profile-aware epoch admission")

    def health(self):
        if super().health() is not True:
            return False
        from install_mcp_admission import https_issuer
        return nginx.verify_profile_https(port=nginx.live_https_port(self.plan), server_name=self.plan["server_name"],
            cert=ROOT / ".install-tls.crt", issuer=https_issuer(self.plan), enabled=False)
