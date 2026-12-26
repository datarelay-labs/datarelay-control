"""Concrete fresh native unit installation and lifecycle operations.

The host installer owns the exclusive transaction lock, authenticated bundle,
fresh-host admission and the service account. This module only manages the
enumerated product units/drop-ins, not arbitrary unit names. Its private
receipt is written before file publication to identify partial installation.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
import stat
import subprocess
import tempfile

from install_transaction import atomic_json, read_json, protected_dir, sync_dir
from install_transaction import current_target, switch_current, RecoveryRequired

API = "datarelay-control-api.service"
SCHEDULER = "datarelay-control-scheduler.service"
MIGRATE = "datarelay-control-migrate.service"
TARGET = "datarelay-control.target"
UNITS = (API, SCHEDULER, MIGRATE, TARGET)
# Root nginx apply watcher: started through the target (Wants/PartOf). Its
# files follow the unit receipt lifecycle; its runtime state is not one of
# the lifecycle-admitted UNITS.
APPLY_PATH = "datarelay-control-nginx-apply.path"
APPLY_SERVICE = "datarelay-control-nginx-apply.service"
APPLY_UNITS = (APPLY_PATH, APPLY_SERVICE)
TMPFILES = "datarelay-control.conf"
SYSTEMD = Path("/etc/systemd/system")
TMPFILES_DIR = Path("/etc/tmpfiles.d")
ROOT = Path("/opt/datarelay-control")
MCP_DROPIN = "50-native-mcp.conf"
DEDICATED_DROPIN = "50-dedicated-postgres.conf"


def expected_file_paths(*, dedicated, with_mcp=False):
    """Canonical mapping from installed unit identity to sealed release path."""
    files = {("unit", name): "packaging/native/systemd/" + name for name in (*UNITS, *APPLY_UNITS)}
    if dedicated:
        for name in (API, SCHEDULER, MIGRATE):
            files[("unit", name + ".d/" + DEDICATED_DROPIN)] = "packaging/native/systemd/dedicated-postgres.conf"
    if with_mcp is True:
        files[("unit", API + ".d/" + MCP_DROPIN)] = "packaging/native/mcp/" + API + ".d/" + MCP_DROPIN
    elif with_mcp is not False:
        raise ValueError("explicit boolean MCP unit profile required")
    files[("tmpfiles", TMPFILES)] = "packaging/native/tmpfiles/" + TMPFILES
    return files


def expected_files(release, *, dedicated, with_mcp=False):
    return {key: (release / path).read_bytes()
            for key, path in expected_file_paths(dedicated=dedicated, with_mcp=with_mcp).items()}


def expected_directories(*, dedicated, with_mcp=False):
    # Preserve ordered, unique directory ownership (API may have two drop-ins).
    return list(dict.fromkeys((kind, Path(name).parent.as_posix())
                for kind, name in expected_file_paths(dedicated=dedicated, with_mcp=with_mcp)
                if Path(name).parent != Path(".")))


def expected_dropins(unit, *, dedicated, with_mcp=False):
    return sorted(str(SYSTEMD / name) for kind, name in
                  expected_file_paths(dedicated=dedicated, with_mcp=with_mcp)
                  if kind == "unit" and Path(name).parent.as_posix() == unit + ".d")


def receipt_matches_profile(receipt, *, dedicated, with_mcp=False):
    # Legacy base receipts remain byte-compatible. Unknown profile markers
    # and an optional receipt passed to a base operation are never admitted.
    return (receipt.get("schema_version") == 1
            and receipt.get("dedicated") is dedicated
            and (receipt.get("runtime_profile") == "mcp" if with_mcp is True
                 else with_mcp is False and "runtime_profile" not in receipt))


def expected_file_digests(release, *, dedicated, with_mcp=False):
    return {key: hashlib.sha256(body).hexdigest()
            for key, body in expected_files(release, dedicated=dedicated, with_mcp=with_mcp).items()}


def verify_profile_directory(path, kind, name, expected, *, allow_missing=False):
    children = {child.name for child in path.iterdir()}
    names = {Path(file).name for file_kind, file in expected
             if file_kind == kind and Path(file).parent.as_posix() == name}
    if not children <= names or (not allow_missing and children != names):
        raise RecoveryRequired("optional unit directory inventory differs")


def checked_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o644 or info.st_nlink != 1):
            raise RecoveryRequired("unexpected managed unit identity or mode")
        data = stream.read(262145)
    if len(data) > 262144:
        raise RecoveryRequired("oversized managed unit")
    return info, hashlib.sha256(data).hexdigest()


def publish(path, data, receipt, receipt_path, row, *, persist=None):
    # Create the inode in the same directory, record its identity before
    # publication, then atomically link without replacing an existing file.
    fd, name = tempfile.mkstemp(prefix=".datarelay-unit-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
        row.update(device=info.st_dev, inode=info.st_ino, status="PUBLISHING")
        (persist() if persist is not None else atomic_json(receipt_path, receipt))
        os.link(temporary, path, follow_symlinks=False)
        temporary.unlink()
        sync_dir(path.parent)
        row["status"] = "PUBLISHED"
        (persist() if persist is not None else atomic_json(receipt_path, receipt))
    finally:
        temporary.unlink(missing_ok=True)


def stage_files(release, journal_root, *, dedicated, with_mcp=False, systemd=SYSTEMD, tmpfiles=TMPFILES_DIR):
    """Publish only absent files and explicitly selected drop-in directories.

    Directory parameters exist for private filesystem tests, not as public
    root overrides. The host adapter below always uses canonical paths.
    """
    journal_root = protected_dir(journal_root)
    bases = {"unit": protected_dir(systemd), "tmpfiles": protected_dir(tmpfiles)}
    files = expected_files(release, dedicated=dedicated, with_mcp=with_mcp)
    path = journal_root / ".install-units.json"
    if path.exists() or path.is_symlink():
        raise RecoveryRequired("unit installation receipt already exists")
    for kind, name in files:
        dest = bases[kind] / name
        if dest.exists() or dest.is_symlink():
            raise FileExistsError("existing product unit or tmpfiles configuration")
        if dest.parent != bases[kind] and (dest.parent.exists() or dest.parent.is_symlink()):
            raise FileExistsError("existing product unit drop-in directory")
    receipt = {"schema_version": 1, "dedicated": dedicated, "files": [], "directories": []}
    if with_mcp:
        receipt["runtime_profile"] = "mcp"
    atomic_json(path, receipt)
    for (kind, name), data in files.items():
        dest = bases[kind] / name
        if dest.parent != bases[kind] and not dest.parent.exists():
            rel = dest.parent.relative_to(bases[kind]).as_posix()
            row = {"kind": kind, "name": rel, "status": "CREATING"}
            receipt["directories"].append(row)
            atomic_json(path, receipt)
            dest.parent.mkdir(mode=0o755)
            sync_dir(dest.parent.parent)
            info = dest.parent.stat()
            row.update(device=info.st_dev, inode=info.st_ino, status="CREATED")
            atomic_json(path, receipt)
        protected_dir(dest.parent)
        row = {"kind": kind, "name": name, "sha256": hashlib.sha256(data).hexdigest(), "status": "PENDING"}
        receipt["files"].append(row)
        atomic_json(path, receipt)
        publish(dest, data, receipt, path, row)
    return True


def inspect_published_files(release, journal_root, *, dedicated, with_mcp=False, replacements=(),
                            allow_missing=False, systemd=SYSTEMD, tmpfiles=TMPFILES_DIR,
                            historical_release=None, historical_digests=None):
    """Inspect the original inventory plus receipt-owned replacement inodes.

    Missing paths are repair candidates only when every other path is
    confirmed. An existing foreign file, even with identical bytes, is not
    a repair candidate. No directories or files are changed here.
    """
    bases = {"unit": protected_dir(systemd), "tmpfiles": protected_dir(tmpfiles)}
    receipt = read_json(protected_dir(journal_root) / ".install-units.json")
    expected = expected_files(release, dedicated=dedicated, with_mcp=with_mcp)
    if historical_digests is not None and historical_release is not None:
        raise RecoveryRequired("conflicting historical unit evidence")
    historical = historical_digests if historical_digests is not None else (
        expected_file_digests(release if historical_release is None else historical_release, dedicated=dedicated, with_mcp=with_mcp))
    if set(historical)!=set(expected):
        raise RecoveryRequired("effective unit inventory differs")
    if not receipt_matches_profile(receipt, dedicated=dedicated, with_mcp=with_mcp):
        raise RecoveryRequired("unit receipt identity mismatch")
    rows = receipt["files"]
    if [(r["kind"], r["name"]) for r in rows] != list(expected):
        raise RecoveryRequired("unit receipt inventory incomplete")
    dirs = receipt["directories"]
    expected_dirs = expected_directories(dedicated=dedicated, with_mcp=with_mcp)
    if [(r["kind"], r["name"]) for r in dirs] != expected_dirs:
        raise RecoveryRequired("unit directory receipt inventory incomplete")
    for row in dirs:
        path = protected_dir(bases[row["kind"]] / row["name"])
        info = path.stat()
        if (row.get("status") != "CREATED" or
                (info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))):
            raise RecoveryRequired("unit directory identity changed")
        if with_mcp:
            verify_profile_directory(path, row["kind"], row["name"], expected, allow_missing=allow_missing)
    overlay = {}
    for row in replacements:
        key = row["kind"], row["name"]
        if (key not in expected or key in overlay or
                row.get("status") not in (("PUBLISHED", "PUBLISHING") if allow_missing else ("PUBLISHED",))):
            raise RecoveryRequired("unexpected unit replacement receipt")
        overlay[key] = row
    paths, missing = [], []
    for original in rows:
        key = original["kind"], original["name"]
        digest = hashlib.sha256(expected[key]).hexdigest()
        if (original.get("status") != "PUBLISHED"
                or original.get("sha256") != historical[key]):
            raise RecoveryRequired("original published unit evidence differs")
        row = overlay.get(key, original)
        if row.get("sha256") != digest:
            raise RecoveryRequired("replacement unit digest differs")
        path = bases[key[0]] / key[1]
        protected_dir(path.parent)
        paths.append(str(path))
        if allow_missing and not path.exists() and not path.is_symlink():
            missing.append(key)
            continue
        info, actual = checked_file(path)
        if ((info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))
                or actual != digest):
            raise RecoveryRequired("published unit evidence differs")
    return paths, missing


def verify_published_files(release, journal_root, *, dedicated, with_mcp=False, replacements=(),
                           systemd=SYSTEMD, tmpfiles=TMPFILES_DIR,historical_release=None, historical_digests=None):
    paths, _ = inspect_published_files(release, journal_root, dedicated=dedicated, with_mcp=with_mcp,
                                      replacements=replacements, systemd=systemd, tmpfiles=tmpfiles,
                                      historical_release=historical_release,historical_digests=historical_digests)
    return paths


def repair_missing_files(release, journal_root, host_receipt, host_state, *,
                         dedicated, with_mcp=False, systemd=SYSTEMD, tmpfiles=TMPFILES_DIR,
                         historical_release=None,persist=None,historical_digests=None):
    """Publish only missing exact unit bytes using existing durable publish.

    Caller holds lifecycle lock, verified original bundle and admitted all
    other resources. The host receipt contains durable repair intent.
    Original unit receipt stays immutable; replacement inodes are recorded
    in the host receipt before publication.
    """
    root = protected_dir(journal_root)
    if persist is None and host_receipt != root / ".install-host.json":
        raise RecoveryRequired("unexpected host receipt")
    def save():
        if persist is None:
            atomic_json(host_receipt,host_state)
        else:
            persist()
    repair = host_state["unit_repair"]
    if repair["status"] != "PUBLISHING":
        raise RecoveryRequired("unit repair intent missing")
    rows = repair["files"]
    _, missing = inspect_published_files(release, root, dedicated=dedicated, with_mcp=with_mcp,
        replacements=rows, allow_missing=True, systemd=systemd, tmpfiles=tmpfiles,
        historical_release=historical_release,historical_digests=historical_digests)
    expected = expected_files(release, dedicated=dedicated, with_mcp=with_mcp)
    bases = {"unit": protected_dir(systemd), "tmpfiles": protected_dir(tmpfiles)}
    # Reconcile a file published before an interrupted receipt update.
    for row in rows:
        key = row["kind"], row["name"]
        if key not in missing and row["status"] == "PUBLISHING":
            sync_dir((bases[key[0]] / key[1]).parent)
            row["status"] = "PUBLISHED"
            save()
    for key in missing:
        path = bases[key[0]] / key[1]
        # A fresh complete inventory check before each publication.
        _, still_missing = inspect_published_files(release, root, dedicated=dedicated, with_mcp=with_mcp,
            replacements=rows, allow_missing=True, systemd=systemd, tmpfiles=tmpfiles,
        historical_release=historical_release,historical_digests=historical_digests)
        if key not in still_missing:
            raise RecoveryRequired("unit appeared during repair")
        row = {"kind": key[0], "name": key[1],
               "sha256": hashlib.sha256(expected[key]).hexdigest(), "status": "PUBLISHING"}
        rows[:] = [old for old in rows if (old["kind"], old["name"]) != key]
        rows.append(row)
        save()
        if persist is None:
            publish(path, expected[key], host_state, host_receipt, row)
        else:
            publish(path, expected[key], host_state, host_receipt, row,persist=save)
    verify_published_files(release, root, dedicated=dedicated, with_mcp=with_mcp, replacements=rows,
                           systemd=systemd, tmpfiles=tmpfiles,historical_release=historical_release,historical_digests=historical_digests)
    return len(missing)


def verify_upgrade_files(source,candidate,journal_root,*,dedicated,with_mcp=False,replacements=(),
                         transitions,systemd=SYSTEMD,tmpfiles=TMPFILES_DIR):
    """Read back candidate units while original receipt stays historical.

    Changes require exact original/repaired inode provenance and completed
    transition evidence. Unchanged units still require original identity.
    """
    import install_upgrade as upgrade
    root = protected_dir(journal_root)
    bases = {"unit":protected_dir(systemd),"tmpfiles":protected_dir(tmpfiles)}
    old,new = expected_files(source,dedicated=dedicated, with_mcp=with_mcp),expected_files(candidate,dedicated=dedicated, with_mcp=with_mcp)
    receipt = read_json(root/".install-units.json")
    if (not receipt_matches_profile(receipt, dedicated=dedicated, with_mcp=with_mcp)
            or [(r["kind"],r["name"]) for r in receipt["files"]]!=list(old)
            or set(old)!=set(new)):
        raise RecoveryRequired("upgrade unit inventory differs")
    dirs = receipt["directories"]
    expected_dirs = expected_directories(dedicated=dedicated, with_mcp=with_mcp)
    if [(r["kind"],r["name"]) for r in dirs]!=expected_dirs:
        raise RecoveryRequired("upgrade unit directory inventory differs")
    for row in dirs:
        path = protected_dir(bases[row["kind"]]/row["name"])
        info = path.stat()
        if row.get("status")!="CREATED" or (info.st_dev,info.st_ino)!=(row["device"],row["inode"]):
            raise RecoveryRequired("upgrade unit directory identity differs")
        if with_mcp:
            verify_profile_directory(path, row["kind"], row["name"], new)
    original = {(r["kind"],r["name"]):r for r in receipt["files"]}
    overlays = {}
    for row in replacements:
        key = row["kind"],row["name"]
        if key not in old or key in overlays or row.get("status")!="PUBLISHED":
            raise RecoveryRequired("upgrade unit repair evidence differs")
        overlays[key] = row
    changed = {"unit:"+kind+":"+name:(kind,name) for kind,name in old if old[kind,name]!=new[kind,name]}
    observed = {}
    for row in transitions:
        label = row.get("key","")
        if not label.startswith("unit:"):
            continue
        if label not in changed or label in observed or row.get("status")!="PUBLISHED":
            raise RecoveryRequired("upgrade unit transition incomplete")
        observed[label]=row
    if set(observed)!=set(changed):
        raise RecoveryRequired("upgrade unit transition inventory differs")
    paths = []
    for key,body in old.items():
        base = original[key]
        old_hash = hashlib.sha256(body).hexdigest()
        if base.get("status")!="PUBLISHED" or base.get("sha256")!=old_hash:
            raise RecoveryRequired("historical unit receipt differs")
        prior = overlays.get(key,base)
        if prior.get("sha256")!=old_hash:
            raise RecoveryRequired("historical unit repair digest differs")
        path = bases[key[0]]/key[1]
        protected_dir(path.parent)
        info,sha = checked_file(path)
        label = "unit:"+key[0]+":"+key[1]
        if label in changed:
            row = observed[label]
            before = row["before"]
            if ((before["identity"]["device"],before["identity"]["inode"])!=(prior["device"],prior["inode"])
                    or before["sha256"]!=old_hash
                    or row["after_sha256"]!=hashlib.sha256(new[key]).hexdigest()
                    or upgrade.inspect_file_transition(path,row,parent_identity=row["parent_identity"])!="NEW"):
                raise RecoveryRequired("candidate unit evidence differs")
        elif ((info.st_dev,info.st_ino)!=(prior["device"],prior["inode"]) or sha!=old_hash):
            raise RecoveryRequired("unchanged unit evidence differs")
        paths.append(str(path))
    return paths


def apply_upgrade_files(source,candidate,journal_root,*,dedicated,with_mcp=False,replacements=(),
                        expected_changes,record,systemd=SYSTEMD,tmpfiles=TMPFILES_DIR,historical_release=None, historical_digests=None):
    """Replace only verified original unit/drop-in/tmpfiles bytes.

    Retain original receipt unchanged. Each new inode/digest is recorded
    through the caller's durable upgrade ledger before atomic replacement.
    Does not reload systemd or start/stop any unit.
    """
    # Local import avoids circular module initialization.
    import install_upgrade as upgrade
    root = protected_dir(journal_root)
    verify_published_files(source,root,dedicated=dedicated,with_mcp=with_mcp,replacements=replacements,
                           systemd=systemd,tmpfiles=tmpfiles,historical_release=historical_release,historical_digests=historical_digests)
    if upgrade.unit_transition(source,candidate,dedicated=dedicated, with_mcp=with_mcp)!=expected_changes:
        raise RecoveryRequired("upgrade unit plan differs")
    old,new = expected_files(source,dedicated=dedicated, with_mcp=with_mcp),expected_files(candidate,dedicated=dedicated, with_mcp=with_mcp)
    bases = {"unit":protected_dir(systemd),"tmpfiles":protected_dir(tmpfiles)}
    original = read_json(root/".install-units.json")
    rows = {(row["kind"],row["name"]):row for row in original["files"]}
    rows.update({(row["kind"],row["name"]):row for row in replacements})
    expected = {}
    for key,body in old.items():
        path = bases[key[0]]/key[1]
        parent = protected_dir(path.parent)
        parent_identity = upgrade.file_identity(parent.lstat())
        info,sha = checked_file(path)
        row = rows[key]
        if ((info.st_dev,info.st_ino)!=(row["device"],row["inode"])
                or sha!=row["sha256"] or sha!=hashlib.sha256(body).hexdigest()):
            raise RecoveryRequired("upgrade original unit evidence differs")
        expected[key]={"path":path,"parent":parent_identity,
                       "before":{"identity":upgrade.file_identity(info),"sha256":sha}}
    # Revalidate all unchanged and newly published files, not only each
    # changed file in isolation. No receipt rewrite is necessary.
    for key,item in expected.items():
        if old[key] == new[key]:
            item["after"]=item["before"]
            continue
        label = "unit:"+key[0]+":"+key[1]
        result = upgrade.replace_owned_file(item["path"],parent_identity=item["parent"],
            before=item["before"],after=new[key],record=lambda evidence:record({"key":label,**evidence}))
        item["after"]={"identity":result["after_identity"],"sha256":result["after_sha256"]}
    for item in expected.values():
        path = item["path"]
        directory = os.open(path.parent,os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            if upgrade.file_identity(os.fstat(directory))!=item["parent"]:
                raise RecoveryRequired("upgrade unit directory changed")
            upgrade.read_owned_at(directory,path.name,item["after"]["identity"],
                                  item["after"]["sha256"],limit=262144)
        finally:
            os.close(directory)
    return True


def check_removal(dest, row, body):
    protected_dir(dest.parent)
    info, digest = checked_file(dest)
    if (row.get("status") not in ("PUBLISHING", "PUBLISHED")
            or (info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))
            or digest != row.get("sha256")
            or digest != hashlib.sha256(body).hexdigest()):
        raise RecoveryRequired("managed unit changed or not owned by transaction")


def remove_files(release, journal_root, *, dedicated, with_mcp=False, systemd=SYSTEMD, tmpfiles=TMPFILES_DIR):
    """Compensate exactly recorded inodes; preserve changed/operator files."""
    journal_root = protected_dir(journal_root)
    path = journal_root / ".install-units.json"
    if not path.exists() and not path.is_symlink():
        return True
    bases = {"unit": protected_dir(systemd), "tmpfiles": protected_dir(tmpfiles)}
    receipt = read_json(path)
    expected = expected_files(release, dedicated=dedicated, with_mcp=with_mcp)
    if not receipt_matches_profile(receipt, dedicated=dedicated, with_mcp=with_mcp):
        raise RecoveryRequired("unit receipt identity mismatch")
    keys = [(row["kind"], row["name"]) for row in receipt["files"]]
    if keys != list(expected)[:len(keys)]:
        raise RecoveryRequired("unexpected unit receipt inventory")
    if with_mcp:
        allowed = expected_directories(dedicated=dedicated, with_mcp=True)
        directories = [(row["kind"], row["name"]) for row in receipt["directories"]]
        if directories != allowed[:len(directories)]:
            raise RecoveryRequired("unexpected drop-in directory inventory")
        for row in receipt["directories"]:
            dest = bases[row["kind"]] / row["name"]
            if not dest.exists() and not dest.is_symlink():
                continue
            info = protected_dir(dest).stat()
            if (row.get("status") != "CREATED"
                    or (info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))):
                raise RecoveryRequired("drop-in directory ownership not confirmed")
            verify_profile_directory(dest, row["kind"], row["name"], keys, allow_missing=True)
        for row in receipt["files"]:
            key = row["kind"], row["name"]
            dest = bases[key[0]] / key[1]
            if not dest.exists() and not dest.is_symlink():
                continue
            check_removal(dest, row, expected[key])
    for row in reversed(receipt["files"]):
        key = row["kind"], row["name"]
        dest = bases[key[0]] / key[1]
        if not dest.exists() and not dest.is_symlink():
            continue
        check_removal(dest, row, expected[key])
        dest.unlink()
        sync_dir(dest.parent)
    allowed_dirs = set(expected_directories(dedicated=dedicated, with_mcp=with_mcp))
    for row in reversed(receipt["directories"]):
        key = row["kind"], row["name"]
        if key not in allowed_dirs:
            raise RecoveryRequired("unexpected drop-in directory")
        dest = bases[key[0]] / key[1]
        if not dest.exists() and not dest.is_symlink():
            continue
        protected_dir(dest)
        info = dest.stat()
        if (row.get("status") != "CREATED"
                or (info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))):
            raise RecoveryRequired("drop-in directory ownership not confirmed")
        dest.rmdir()  # never remove unknown content
        sync_dir(dest.parent)
    return True


def command(*args, timeout=30):
    return subprocess.run(args, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                          "LC_ALL": "C.UTF-8", "SYSTEMD_PAGER": "cat"},
                          text=True, capture_output=True, timeout=timeout)


class NativeServices:
    """Canonical host adapter; caller must hold the install lifecycle lock."""

    def __init__(self, release, *, dedicated, with_mcp=False, run=command):
        self.release = Path(release)
        self.dedicated = dedicated
        if type(with_mcp) is not bool:
            raise ValueError("explicit boolean MCP service profile required")
        self.with_mcp = with_mcp
        self.run = run
        self.target = "releases/" + self.release.name
        if self.release != ROOT / self.target:
            raise ValueError("service adapter requires canonical final release path")

    def ctl(self, *args, timeout=30):
        result = self.run("/usr/bin/systemctl", *args, timeout=timeout)
        if result.returncode:
            raise RuntimeError("systemd lifecycle command failed")
        return result.stdout.strip()

    def state(self, unit):
        if unit not in UNITS:
            raise ValueError("unexpected unit")
        out = self.ctl("show", "--property=LoadState,ActiveState,SubState,Result,UnitFileState", unit)
        result = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if not {"LoadState", "ActiveState", "SubState"} <= result.keys():
            raise RuntimeError("incomplete systemd state")
        return result

    def maintenance_snapshot(self, *, allow_reload=False):
        """Exact loaded definitions and settled runtime, no effect."""
        rows = {}
        for unit in UNITS:
            out = self.ctl("show", "--all",
                "--property=LoadState,ActiveState,SubState,FragmentPath,DropInPaths,NeedDaemonReload,Job,UnitFileState",
                unit)
            row = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            dropins = expected_dropins(unit, dedicated=self.dedicated, with_mcp=self.with_mcp)
            if (row.get("LoadState") != "loaded" or row.get("FragmentPath") != str(SYSTEMD / unit)
                    or row.get("DropInPaths", "").split() != dropins or "DropInPaths" not in row
                    or row.get("NeedDaemonReload") not in (("no","yes") if allow_reload else ("no",))
                    or row.get("Job") != ""):
                raise RecoveryRequired("loaded product unit definition differs or has pending job")
            active = row.get("ActiveState")
            if unit == TARGET:
                if active not in ("active", "inactive") or row.get("UnitFileState") != "enabled":
                    raise RecoveryRequired("runtime target is not settled and enabled")
            elif unit == MIGRATE:
                if active != "inactive":
                    raise RecoveryRequired("migration unit is not inactive")
            elif not ((active == "inactive" and row.get("SubState") == "dead")
                      or (active == "active" and row.get("SubState") == "running")):
                raise RecoveryRequired("runtime unit is not active or cleanly inactive")
            rows[unit] = active
        return rows

    def profile_runtime_snapshot(self, *, api_active, allow_reload=False):
        """Observe the exact loaded API profile and scheduler process identity.

        Read-only observation for a future API-only transition. The caller
        must verify the resource receipts before using this evidence.
        """
        if type(api_active) is not bool:
            raise ValueError("explicit API state required")
        expected = {API: "active" if api_active else "inactive",
                    SCHEDULER: "active", TARGET: "active", MIGRATE: "inactive"}
        if self.maintenance_snapshot(allow_reload=allow_reload) != expected:
            raise RecoveryRequired("profile runtime not settled")
        out = self.ctl("show", "--all",
                       "--property=MainPID,InvocationID,ExecMainStartTimestampMonotonic,ActiveState,SubState,Job",
                       SCHEDULER)
        row = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if (row.get("ActiveState") != "active" or row.get("SubState") != "running"
                or row.get("Job") != "" or not re.fullmatch(r"[1-9][0-9]*", row.get("MainPID", ""))
                or not re.fullmatch(r"[1-9][0-9]*", row.get("ExecMainStartTimestampMonotonic", ""))
                or not re.fullmatch(r"[0-9a-f]{32}", row.get("InvocationID", ""))
                or row["InvocationID"] == "0"*32 or self.maintenance_snapshot(allow_reload=allow_reload) != expected):
            raise RecoveryRequired("scheduler continuity evidence unavailable")
        return {key: row[key] for key in ("MainPID", "InvocationID", "ExecMainStartTimestampMonotonic")}

    def verify_profile_runtime_continuity(self, before, *, api_active, allow_reload=False):
        observed = self.profile_runtime_snapshot(api_active=api_active, allow_reload=allow_reload)
        if observed != before:
            raise RecoveryRequired("scheduler process changed during profile transition")
        return observed

    def verify_api_stop_boundary(self):
        # A stop job must not propagate to another service or target.
        # Inspect both direct and reverse relationships; Wants/PartOf on
        # the API itself do not propagate stopping the API to the target.
        keys = ("ConsistsOf", "BoundBy", "RequiredBy", "RequisiteOf",
                "PropagatesStopTo", "OnFailure", "OnSuccess", "Conflicts")
        out = self.ctl("show", "--all", "--property=" + ",".join(keys), API)
        row = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if (set(row) != set(keys) or any(row[key] for key in keys[:-1])
                or set(row["Conflicts"].split()) - {"shutdown.target", "soft-reboot.target"}):
            raise RecoveryRequired("API stop propagation boundary differs")

    def profile_stop_api(self, baseline):
        self.verify_profile_runtime_continuity(baseline, api_active=True)
        self.verify_api_stop_boundary()
        self.verify_profile_runtime_continuity(baseline, api_active=True)
        self.ctl("stop", "--job-mode=fail", API, timeout=180)
        self.verify_profile_runtime_continuity(baseline, api_active=False)
        return True

    def profile_reload_to(self, target, baseline):
        if (not isinstance(target, NativeServices) or target.release != self.release
                or target.dedicated != self.dedicated or target.with_mcp is self.with_mcp
                or target.run is not self.run):
            raise ValueError("profile reload must preserve the same release and manager")
        self.verify_profile_runtime_continuity(baseline, api_active=False, allow_reload=True)
        self.ctl("daemon-reload")
        target.verify_profile_runtime_continuity(baseline, api_active=False)
        return True

    def profile_start_api(self, baseline):
        self.verify_profile_runtime_continuity(baseline, api_active=False)
        self.verify_repair_dependencies(API)
        self.verify_profile_runtime_continuity(baseline, api_active=False)
        self.ctl("start", "--job-mode=fail", API, timeout=180)
        self.verify_profile_runtime_continuity(baseline, api_active=True)
        return True

    def runtime_repair_candidates(self):
        """Repair individual inactive services only with active target."""
        rows = self.maintenance_snapshot()
        if rows[TARGET] != "active":
            raise RecoveryRequired("runtime target is not active and enabled")
        return [name for name in (API, SCHEDULER) if rows[name] == "inactive"]

    def maintenance_stopped(self):
        return all(state == "inactive" for state in self.maintenance_snapshot().values())

    def reload_upgrade_units(self):
        """Only reload after the caller verified every installed unit file."""
        if any(value != "inactive" for value in self.maintenance_snapshot(allow_reload=True).values()):
            raise RecoveryRequired("runtime active before daemon reload")
        self.ctl("daemon-reload")
        return self.maintenance_stopped()

    def quiesce_for_restore(self):
        # Stop scheduler first, then API, then target. Do not disable the
        # installed target, reload the manager or touch database/nginx.
        for unit in (SCHEDULER, API, TARGET):
            if self.maintenance_snapshot()[unit] == "active":
                self.ctl("stop", "--job-mode=fail", unit, timeout=180)
                if self.maintenance_snapshot()[unit] != "inactive":
                    raise RecoveryRequired("runtime stop not confirmed")
        return self.maintenance_stopped()

    def resume_after_restore(self):
        if not self.maintenance_stopped():
            raise RecoveryRequired("runtime not quiescent before activation")
        for unit in (API, SCHEDULER):
            self.verify_repair_dependencies(unit)
        out = self.ctl("show", "--all", "--property=Wants,Requires,Requisite,BindsTo,Upholds,Conflicts,OnFailure,OnSuccess", TARGET)
        row = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        keys = ("Requires","Requisite","BindsTo","Upholds","Conflicts","OnFailure","OnSuccess")
        # A target published before the nginx apply watcher existed (for
        # example a rollback target) wants only the runtime services.
        if (set(row.get("Wants","").split()) not in ({API,SCHEDULER},{API,SCHEDULER,APPLY_PATH})
                or any(row.get(k) != "" for k in keys if k != "Conflicts")
                or "Conflicts" not in row
                or set(row["Conflicts"].split()) - {"shutdown.target","soft-reboot.target"}):
            raise RecoveryRequired("runtime target dependencies differ")
        if not self.maintenance_stopped():
            raise RecoveryRequired("runtime changed before activation")
        self.ctl("start", "--job-mode=fail", TARGET, timeout=180)
        rows = self.maintenance_snapshot()
        return all(rows[name] == "active" for name in (API, SCHEDULER, TARGET))

    def verify_repair_dependencies(self, unit):
        """Refuse dependency activation or unrelated conflict effects."""
        if unit not in (API, SCHEDULER):
            raise ValueError("unexpected runtime repair unit")
        keys = ("Wants", "Requires", "Requisite", "BindsTo", "Upholds",
                "Conflicts", "OnFailure", "OnSuccess")
        out = self.ctl("show", "--all", "--property=" + ",".join((*keys, "PrivateTmp")), unit)
        row = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        wants = {"network-online.target"}
        if self.dedicated:
            wants.add("postgresql@16-drcontrol.service")
        if not set(keys) <= row.keys():
            raise RecoveryRequired("incomplete runtime dependency properties")
        # systemd 255 adds a weak tmp.mount dependency for PrivateTmp=yes,
        # including on hosts with no separate /tmp mount. Do not treat it
        # as an operator-added service or start a dormant mount.
        observed_wants = set(row["Wants"].split())
        implicit_tmp = observed_wants - wants == {"tmp.mount"} and row.get("PrivateTmp") == "yes"
        if observed_wants != wants and not (implicit_tmp and wants <= observed_wants):
            raise RecoveryRequired("unexpected runtime wants")
        if any(row[name] for name in ("BindsTo", "Upholds", "OnFailure", "OnSuccess")):
            raise RecoveryRequired("unexpected runtime dependency hook")
        conflicts = set(row["Conflicts"].split())
        if conflicts - {"shutdown.target", "soft-reboot.target"}:
            raise RecoveryRequired("unexpected runtime conflict")
        hard = set(row["Requires"].split()) | set(row["Requisite"].split())
        if implicit_tmp:
            out = self.ctl("show", "--all", "--property=LoadState,ActiveState,Job", "--", "tmp.mount")
            state = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            pair = (state.get("LoadState"), state.get("ActiveState"))
            allowed = {("loaded", "active")}
            if "tmp.mount" not in hard:
                allowed.add(("not-found", "inactive"))
            if pair not in allowed or state.get("Job") != "":
                raise RecoveryRequired("implicit private tmp mount not settled")
        needed = wants | hard
        if needed & conflicts:
            raise RecoveryRequired("conflicting runtime dependency")
        for name in sorted(needed | conflicts):
            out = self.ctl("show", "--all", "--property=ActiveState,Job", "--", name)
            state = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            expected = "active" if name in needed else "inactive"
            if state.get("ActiveState") != expected or state.get("Job") != "":
                raise RecoveryRequired("runtime dependency or conflict not settled")

    def start_repair_unit(self, unit):
        if unit not in (API, SCHEDULER):
            raise ValueError("unexpected runtime repair unit")
        if unit not in self.runtime_repair_candidates():
            return False
        self.verify_repair_dependencies(unit)
        if unit not in self.runtime_repair_candidates():
            return False
        self.ctl("start", "--job-mode=fail", unit, timeout=180)
        return unit not in self.runtime_repair_candidates()

    def stage(self):
        if self.with_mcp:
            raise RecoveryRequired("optional MCP host staging requires lifecycle admission")
        if current_target(ROOT) is not None:
            raise RecoveryRequired("existing current release requires repair or upgrade")
        stage_files(self.release, ROOT, dedicated=self.dedicated)
        if not switch_current(ROOT, expected=None, target=self.target):
            raise RecoveryRequired("candidate current switch failed")
        if self.run("/usr/bin/systemd-tmpfiles", "--create",
                    str(TMPFILES_DIR / TMPFILES)).returncode:
            raise RuntimeError("runtime tmpfiles creation failed")
        self.ctl("daemon-reload")
        return all(self.state(name)["LoadState"] == "loaded" for name in UNITS)

    def migrate(self):
        from install_database import migrate_fresh
        return migrate_fresh(self.release, Path("/etc/datarelay-control/datarelay-control.env"),
                             run_migrate_unit=self.start_migrate_unit)["db_revision_is_head"] is True

    def start_migrate_unit(self):
        # The migrate unit must run once, only after staged units and current
        # are ready, and before any API/scheduler activation.
        if any(self.state(unit)["ActiveState"] != "inactive" for unit in (API, SCHEDULER, TARGET)):
            raise RecoveryRequired("runtime active before migration")
        self.ctl("start", MIGRATE, timeout=660)
        status = self.state(MIGRATE)
        return status["ActiveState"] == "inactive" and status.get("Result") == "success"

    def stop_migration(self):
        self.ctl("stop", MIGRATE, timeout=180)
        return self.state(MIGRATE)["ActiveState"] == "inactive"

    def activate(self):
        if self.with_mcp:
            raise RecoveryRequired("optional MCP activation requires profile transition")
        self.ctl("enable", TARGET)
        self.ctl("start", TARGET, timeout=180)
        return (self.state(TARGET).get("UnitFileState") == "enabled"
                and all(self.state(name)["ActiveState"] == "active"
                        for name in (TARGET, API, SCHEDULER)))

    def uninstall_stopped(self, *, unloaded=False):
        """Require inactive settled product units, no unexpected loaded paths."""
        for unit in UNITS:
            out=self.ctl("show","--all",
                "--property=LoadState,ActiveState,FragmentPath,DropInPaths,Job,UnitFileState",unit)
            row=dict(line.split("=",1) for line in out.splitlines() if "=" in line)
            if row.get("ActiveState")!="inactive" or row.get("Job")!="":
                return False
            if row.get("LoadState")=="not-found":
                if row.get("FragmentPath")!="" or row.get("DropInPaths")!="":
                    return False
                continue
            if unloaded or row.get("LoadState")!="loaded" or row.get("FragmentPath")!=str(SYSTEMD/unit):
                return False
            dropins=expected_dropins(unit, dedicated=self.dedicated, with_mcp=self.with_mcp)
            if ("DropInPaths" not in row or row["DropInPaths"].split()!=dropins
                    or row.get("UnitFileState")!=("disabled" if unit==TARGET else "static")):
                return False
        return True

    def uninstall_unloaded(self):
        return self.uninstall_stopped(unloaded=True)

    def deactivate(self):
        # Stop product runtime and any in-flight migration explicitly, even
        # if systemd target start failed partway. Never stop PostgreSQL here.
        self.ctl("stop", TARGET, API, SCHEDULER, MIGRATE, timeout=180)
        self.ctl("disable", TARGET)
        return all(self.state(name)["ActiveState"] == "inactive" for name in UNITS)

    def unstage(self):
        if self.with_mcp:
            raise RecoveryRequired("optional MCP removal requires profile transition")
        # Stage can fail before the manager loads any units. Do not issue
        # service commands for unowned/unloaded units in this phase.
        for unit in UNITS:
            status = self.state(unit)
            if status["ActiveState"] not in ("inactive", "failed"):
                raise RecoveryRequired("unit not stopped; preserve dependencies")
        remove_files(self.release, ROOT, dedicated=self.dedicated)
        self.ctl("daemon-reload")
        current = current_target(ROOT)
        if current not in (None, self.target):
            raise RecoveryRequired("current changed")
        return switch_current(ROOT, expected=current, target=None)
