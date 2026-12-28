"""Hosted failure boundaries: verified reversal vs explicit DB recovery."""
from contextlib import contextmanager
from pathlib import Path
import subprocess

from qualification_artifacts import VERSIONS
from fault_bundle import REVISION
from qualify_initial import operator_call, fixture_snapshot, require
from qualify_modes import plan_install, install_and_admit
from qualify_removal import cluster_binding
from qualify_transitions import product_probe, secret_fingerprints, ROOT


@contextmanager
def fail_after_switch(host):
    # Test-only process-local injection after the real authenticated switch
    # adapter succeeds. No changes to production code or installed files.
    original=host.FreshHost.upgrade_switch
    triggered=[]
    def inject(self,execution):
        result=original(self,execution)
        if result is True:
            triggered.append(True)
            raise RuntimeError("qualification intentional pre-migration failure")
        return result
    host.FreshHost.upgrade_switch=inject
    try:
        yield triggered
    finally:
        host.FreshHost.upgrade_switch=original


def qualify_failure(operator,base,directory,scenario,record):
    require(scenario in ("pre-migration-failure","migration-failure"),"unknown failure scenario")
    before=fixture_snapshot()
    _,sha=plan_install(operator,base,"dedicated")
    install_and_admit(operator,base,sha,"dedicated")
    db=cluster_binding(operator)
    secrets=secret_fingerprints()
    product_probe(operator,"create")
    product_probe(operator,"pre-upgrade")
    candidate=["--candidate-bundle",str(directory/VERSIONS[1])]
    def call(op,*opts,effect=False,expected="SUCCESS",expected_code=0):
        return operator_call(operator,base,op,*opts,effect=effect,expected=expected,expected_code=expected_code)
    def receipt():
        return operator.host.tx.read_json(ROOT/operator.host.upgrade.RECEIPT)
    def readback():
        require((ROOT/"current").readlink()==Path("releases")/VERSIONS[0],"original pointer not restored")
        call("status",expected="ALREADY_INSTALLED")
        require(product_probe(operator,"read")=="pre-upgrade" and secret_fingerprints()==secrets
                and fixture_snapshot()==before,"reversal data, configuration or independent fixture differs")
    call("upgrade-stage",*candidate,"--confirm","UPGRADE",effect=True,expected="PREPARED")
    args=(*candidate,"--confirm","UPGRADE","--writers-quiesced")
    if scenario=="pre-migration-failure":
        with fail_after_switch(operator.host) as triggered:
            call("upgrade",*args,effect=True,expected="ROLLED_BACK",expected_code=5)
        row=receipt()
        require(triggered==[True] and row["status"]=="ROLLED_BACK"
                and row["execution"]["rollback_verified"] is True and row["execution"]["migration_possible"] is False,
                "automatic pre-migration rollback evidence differs")
        readback()
        require(cluster_binding(operator)==db,"pre-migration rollback replaced database")
        record("upgrade-failure-autorollback-before-migration",actual_switch=True,verified_reversal=True)
        return
    call("upgrade",*args,effect=True,expected="RECOVERY_REQUIRED",expected_code=6)
    row=receipt()
    require(row["status"]=="RECOVERY_REQUIRED" and row["phase"]=="MIGRATING"
            and row["execution"]["migration_possible"] is True and row["candidate_head"]==REVISION,
            "failed migration did not retain uncertain intent")
    # Verify the actual migration service encountered the intended fixture.
    journal=subprocess.run(["journalctl","-u","datarelay-control-migrate.service","-b","--no-pager"],
                           capture_output=True,text=True,timeout=30)
    require(journal.returncode==0 and "NATIVE_QUALIFICATION_INTENTIONAL_MIGRATION_FAILURE" in journal.stdout,
            "intended migration fault not observed")
    require(cluster_binding(operator)==db and fixture_snapshot()==before,"failed migration changed independent identity")
    # The real oneshot is failed after the intentional exception. Explicit
    # fixture-operator acknowledgement clears only that failed unit state;
    # no start or migration replay, no change to the durable receipt.
    state=subprocess.run(["systemctl","show","--property=ActiveState","--value","datarelay-control-migrate.service"],
                         capture_output=True,text=True,timeout=20,check=True).stdout.strip()
    require(state=="failed","expected failed migration unit not observed")
    subprocess.run(["systemctl","reset-failed","datarelay-control-migrate.service"],
                   check=True,capture_output=True,timeout=20)
    require(receipt()==row,"failed unit acknowledgement changed receipt")
    ref=operator.host.upgrade.digest(row)
    plan=call("recovery-plan","--expected-receipt-sha256",ref,expected="REQUIRES_EXPLICIT_RECOVERY")
    require(plan["database_identity_recorded"] and plan["automatic_replay_allowed"] is False
            and plan["recovery_authorized"] is False,"uncertain recovery plan differs")
    record("failed-migration-fail-closed",migration_intent_preserved=True,automatic_replay=False)
    prepared=call("recovery-prepare",*candidate,"--confirm","RECOVER","--writers-quiesced",
        "--expected-receipt-sha256",ref,"--expected-plan-sha256",plan["recovery_plan_sha256"],
        effect=True,expected="AWAITING_EXPLICIT_RESTORE",expected_code=6)
    restored=call("recovery-restore",*candidate,"--confirm","RESTORE","--writers-quiesced",
        "--expected-receipt-sha256",prepared["receipt_sha256"],effect=True,
        expected="AWAITING_RESOURCE_RECOVERY",expected_code=6)
    call("recovery-complete",*candidate,"--confirm","RECOVER","--writers-quiesced",
        "--expected-receipt-sha256",restored["receipt_sha256"],effect=True,expected="RECOVERED")
    readback()
    final=receipt()
    after=cluster_binding(operator)
    require(final["status"]=="ROLLED_BACK" and final["execution"]["recovery"]["status"]=="COMPLETE"
            and after["system_identifier"]==db["system_identifier"] and after["database_oid"]!=db["database_oid"],
            "explicit recovery terminal evidence differs")
    record("failed-migration-explicit-recovery",verified_reversal=True,safety_backup=True,
           original_data_restored=True)
