"""Keep-data removal/reinstall and purge qualification on the same disposable VM.

Called only after the fixed alongside install/upgrade/rollback/restore
scenario has admitted the test installation. All SQL observations and
paths are fixed to its canonical dedicated resources.
"""
import grp
import os
from pathlib import Path
import pwd
import socket

from qualification_artifacts import VERSIONS
from qualify_initial import operator_call, fixture_snapshot, require, file_hash, run
from qualify_transitions import ROOT, STATE, CONFIG, product_probe, secret_fingerprints

EVIDENCE = Path("/opt/.datarelay-control-uninstall")
PGDATA = Path("/var/lib/postgresql/16/drcontrol")
PGCONF = Path("/etc/postgresql/16/drcontrol")
ETC = CONFIG.parent
LOG = Path("/var/lib/datarelay-control-logs")
RUNTIME = Path("/run/datarelay-control")
BACKUPS = STATE/"backups"


def cluster_binding(operator):
    observed=operator.host.database.dedicated_restore_identity(socket_dir=Path("/run/postgresql"),
        data_directory=PGDATA, port=55433, administrator="postgres")
    return {k:observed[k] for k in ("system_identifier","database_oid","data_directory","port")}


def account_binding():
    user=pwd.getpwnam("datarelay-control")
    group=grp.getgrnam("datarelay-control")
    return (user.pw_uid,user.pw_gid,group.gr_gid)


def backup_binding():
    # Archive bytes remain private. Only boolean verification is emitted.
    return {p.name:file_hash(p) for p in BACKUPS.iterdir() if p.is_file()}


def package_binding():
    return file_hash(Path("/var/lib/dpkg/status")), file_hash(Path("/var/lib/apt/extended_states"))


def marker_without_runtime(operator):
    # No application release or external endpoint is needed for this
    # readback. Require the exact dedicated cluster before selecting it.
    cluster_binding(operator)
    return run(["runuser","-u","postgres","--","psql","--cluster","16/drcontrol",
        "-XAt","-v","ON_ERROR_STOP=1","-d","datarelay_control",
        "-c","SELECT marker FROM public.native_qualification_probe ORDER BY id"])


def assert_removed_runtime():
    require(not os.path.lexists(ROOT), "installation root still present")
    require(not os.path.lexists("/etc/nginx/conf.d/datarelay-control.conf"), "product nginx site remains")
    require(not os.path.lexists("/etc/tmpfiles.d/datarelay-control.conf"), "product tmpfiles configuration remains")
    require(not list(Path("/etc/systemd/system").glob("datarelay-control-*"))
            and not os.path.lexists("/etc/systemd/system/datarelay-control.target"), "product unit files remain")
    require(run(["systemctl","is-active","nginx"])=="active","shared nginx not active")


def qualify_removal(operator, base, before, record):
    def call(operation,*options,effect=False,expected="SUCCESS"):
        return operator_call(operator,base,operation,*options,effect=effect,expected=expected)
    def independent():
        require(fixture_snapshot()==before,"independent alongside fixture changed")
    def uninstall():
        plan=call("uninstall-plan",expected="PLANNED")
        require(plan["mode"]=="dedicated" and plan["active_version"]==VERSIONS[0]
                and plan["keep_database"] and plan["keep_os_packages"] and plan["keep_service_account"]
                and plan["purge"] is False,"keep-data plan differs")
        result=call("uninstall","--confirm","UNINSTALL","--expected-plan-sha256",
            plan["uninstall_plan_sha256"],effect=True,expected="UNINSTALLED")
        history=call("uninstall-status",expected="UNINSTALLED")
        require(history["receipt_sha256"]==result["receipt_sha256"] and history["phase"]=="COMPLETE",
                "uninstall receipt differs")
        assert_removed_runtime()
        require(marker_without_runtime(operator)=="initial","uninstall changed database contents")
        require(cluster_binding(operator)==database,"uninstall replaced dedicated database")
        require(account_binding()==account and secret_fingerprints()==secrets,
                "uninstall changed retained account or secrets")
        require(backup_binding()==backups,"uninstall changed retained backups")
        require(package_binding()==packages,"uninstall changed packages")
        independent()
        return result
    require(product_probe(operator,"read")=="initial","restore fixture not admitted")
    database=cluster_binding(operator)
    account=account_binding()
    secrets=secret_fingerprints()
    backups=backup_binding()
    require(bool(backups),"no verified backup artifacts to retain")
    packages=package_binding()
    removed=uninstall()
    record("keep-data-uninstall",data_preserved=True,backups_preserved=True,unchanged_independent_fixture=True)
    plan=call("retained-reinstall-plan",expected="PLANNED")
    require(plan["database_identity"]=={"mode":"dedicated",**database}
            and plan["uninstall_receipt_sha256"]==removed["receipt_sha256"]
            and plan["no_fresh_database"] and plan["no_seed"] and plan["no_secret_rotation"]
            and plan["execution_authorized"] is False,"retained reinstall plan differs")
    staged=call("retained-reinstall-stage","--confirm","REINSTALL","--writers-quiesced",
                "--expected-plan-sha256",plan["reinstall_plan_sha256"],effect=True,expected="STAGED")
    require(not os.path.lexists(ROOT/"current") and staged["activation_authorized"] is False,
            "retained preparation activated runtime")
    stage_status=call("retained-reinstall-status",expected="STAGED")
    require(stage_status["receipt_sha256"]==staged["receipt_sha256"]
            and stage_status["activation_authorized"] is False and stage_status["phase"]=="STAGED",
            "public retained reinstall status differs")
    require(marker_without_runtime(operator)=="initial" and cluster_binding(operator)==database,
            "retained preparation changed database")
    result=call("retained-reinstall-activate","--confirm","REINSTALL","--writers-quiesced",
                "--expected-receipt-sha256",staged["receipt_sha256"],effect=True,expected="REINSTALLED")
    archive=ROOT.parent/(EVIDENCE.name+"-reinstalled-"+staged["receipt_sha256"])
    require(result["database_reused"] and result["archive"]==str(archive) and archive.is_dir()
            and not EVIDENCE.exists(),"retained epoch archive differs")
    call("status",expected="ALREADY_INSTALLED")
    require(product_probe(operator,"read")=="initial" and cluster_binding(operator)==database,
            "retained activation did not reuse data")
    require(account_binding()==account and secret_fingerprints()==secrets and backup_binding()==backups,
            "retained activation changed account, secrets or backup")
    require(package_binding()==packages,"retained activation changed packages")
    independent()
    record("retained-reinstall",same_database_identity=True,retained_epoch_verified=True,
           unchanged_independent_fixture=True)
    # A second keep-data uninstall proves the new epoch is independently
    # admissible, then supplies the exact input for explicit test-only purge.
    uninstall()
    purge=call("purge-plan",expected="PLANNED")
    require(purge["mode"]=="dedicated" and purge["hostname"]==socket.gethostname(),
            "purge scope differs")
    result=call("purge","--confirm-purge",socket.gethostname(),"--writers-quiesced",
        "--expected-plan-sha256",purge["purge_plan_sha256"],effect=True,expected="PURGED")
    require(result["os_packages_retained"] and result["external_database_retained"] is False,
            "dedicated purge terminal evidence differs")
    assert_removed_runtime()
    require(all(not os.path.lexists(path) for path in (ETC,STATE,LOG,RUNTIME,PGDATA,PGCONF)),
            "product purge resource remains")
    for lookup in (pwd.getpwnam,grp.getgrnam):
        try:
            lookup("datarelay-control")
        except KeyError:
            pass
        else:
            raise RuntimeError("product account or group remains")
    require(package_binding()==packages,"purge changed OS packages")
    independent()
    status=call("purge-status",expected="PURGED")
    require(status["receipt_sha256"]==result["receipt_sha256"] and status["historical"] is True
            and status["os_packages_retained"] is True and status["external_database_retained"] is False,
            "public historical purge status differs")
    archived=call("archive-purge","--confirm","ARCHIVE","--expected-receipt-sha256",
        result["receipt_sha256"],effect=True,expected="EVIDENCE_ARCHIVED")
    expected=ROOT.parent/(EVIDENCE.name+"-purged-"+result["receipt_sha256"])
    require(archived["archive"]==str(expected) and expected.is_dir() and archive.is_dir()
            and not EVIDENCE.exists(),"purge evidence archive differs")
    independent()
    record("uninstall-purge",dedicated_resources_absent=True,os_packages_retained=True,
           prior_epoch_evidence_preserved=True,unchanged_independent_fixture=True)
