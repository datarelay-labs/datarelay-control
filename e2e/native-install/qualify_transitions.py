"""Hosted qualification continuation after an admitted dedicated installation.

Only fixed test data in the dedicated disposable 16/drcontrol database
is modified. No arbitrary DB endpoint, SQL argument or host override.
"""
import json
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from qualification_artifacts import VERSIONS
from qualify_initial import operator_call, fixture_snapshot, require, file_hash

ROOT = Path("/opt/datarelay-control")
STATE = Path("/var/lib/datarelay-control")
CONFIG = Path("/etc/datarelay-control/datarelay-control.env")
TABLE = "native_qualification_probe"
SQL = {
    "create": f"CREATE TABLE public.{TABLE} (id integer PRIMARY KEY, marker text NOT NULL); "
              f"INSERT INTO public.{TABLE} VALUES (1, 'initial');",
    "pre-upgrade": f"UPDATE public.{TABLE} SET marker='pre-upgrade' WHERE id=1;",
    "post-upgrade": f"UPDATE public.{TABLE} SET marker='post-upgrade' WHERE id=1;",
    "read": f"SELECT marker FROM public.{TABLE} ORDER BY id;",
}


def product_probe(operator, operation):
    require(operation in SQL, "unknown qualification probe")
    host = operator.host
    # Check the fixed canonical installation rather than trusting a
    # connection string supplied by test runner environment or command line.
    release = (ROOT/"current").resolve(strict=True)
    require(release.parent == ROOT/"releases" and release.name in VERSIONS,
            "unexpected qualification release")
    values = host.database.read_config(release, CONFIG)
    url = values["DATABASE_URL"]
    parsed = urlsplit(url)
    require((parsed.hostname, parsed.port, parsed.username, parsed.path) ==
            ("127.0.0.1", 55433, "datarelay_control", "/datarelay_control"),
            "unexpected qualification database endpoint")
    identity = host.database.dedicated_restore_identity(socket_dir=Path("/run/postgresql"),
        data_directory=Path("/var/lib/postgresql/16/drcontrol"), port=55433, administrator="postgres")
    require(identity["restricted"] and identity["login"], "qualification database role differs")
    env = host.backup.connection_env(url)
    # The sanitized DSN carries no password, and the process's output is
    # not forwarded on error. The probe performs only fixed fixture SQL.
    result = subprocess.run(["/usr/lib/postgresql/16/bin/psql", "--dbname", env["DATABASE_URL"],
                            "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", SQL[operation]],
                            env=env, capture_output=True, text=True, timeout=60)
    require(result.returncode == 0, "qualification fixture SQL failed")
    return result.stdout.strip()


def assert_marker(probe, expected):
    require(probe("read") == expected, "qualification data marker differs")


def secret_fingerprints():
    # No secret bytes in evidence, and config may be atomically republished
    # during a version transition. TLS and exact original config bytes are
    # compared after rollback and restore, not inode equality.
    return [file_hash(p) for p in (CONFIG, STATE/"tls/server.crt", STATE/"tls/server.key")]


def qualify_transitions(operator, base, directory, before, record):
    """Run actual operations in a fixed order, stop at first failed readback."""
    candidate = str(directory/VERSIONS[1])
    active = ["--active-bundle", candidate]
    next_bundle = ["--candidate-bundle", candidate]
    def call(operation, *options, effect=False, expected="SUCCESS"):
        return operator_call(operator, base, operation, *options, effect=effect, expected=expected)
    def check_fixture():
        require(fixture_snapshot() == before, "independent alongside fixture changed")
    def probe(operation):
        return product_probe(operator, operation)
    def check_active(version, *options):
        require((ROOT/"current").readlink() == Path("releases")/version, "active version differs")
        call("status", *options, expected="ALREADY_INSTALLED")
        check_fixture()
    initial_secrets = secret_fingerprints()
    probe("create")
    assert_marker(probe, "initial")
    backup = call("backup", "--with-config", effect=True, expected="BACKED_UP")["archive"]
    dump = backup["dump"]
    require(operator.host.backup.DUMP.fullmatch(dump["name"]) is not None,
            "unexpected backup artifact name")
    require(backup["version"] == VERSIONS[0] and backup["config"] is not None,
            "backup source evidence differs")
    check_fixture()
    record("online-backup", unchanged_independent_fixture=True, archive_sha256=dump["sha256"])
    probe("pre-upgrade")
    assert_marker(probe, "pre-upgrade")
    prepared = call("upgrade-stage", *next_bundle, "--confirm", "UPGRADE", effect=True, expected="PREPARED")
    require(prepared["candidate"]["version"] == VERSIONS[1] and prepared["package_actions"] == [],
            "same-commit candidate or package closure differs")
    check_active(VERSIONS[0])
    assert_marker(probe, "pre-upgrade")
    require(secret_fingerprints() == initial_secrets, "upgrade staging changed retained secrets")
    record("upgrade-stage", original_active=True, no_package_changes=True)
    call("upgrade", *next_bundle, "--confirm", "UPGRADE", "--writers-quiesced", effect=True)
    check_active(VERSIONS[1], *active)
    assert_marker(probe, "pre-upgrade")
    require(secret_fingerprints()[1:] == initial_secrets[1:], "upgrade changed TLS")
    record("upgrade-n-1", data_preserved=True, unchanged_independent_fixture=True)
    probe("post-upgrade")
    assert_marker(probe, "post-upgrade")
    rollback = call("rollback-plan", *active, expected="PLANNED")
    require(rollback["source"]["version"] == VERSIONS[1] and rollback["target"]["version"] == VERSIONS[0],
            "rollback source or target differs")
    call("rollback", *active, "--expected-plan-sha256", rollback["rollback_plan_sha256"],
         "--confirm", "ROLLBACK", "--writers-quiesced", effect=True)
    check_active(VERSIONS[0])
    assert_marker(probe, "pre-upgrade")
    require(secret_fingerprints() == initial_secrets, "rollback did not recover original config and TLS")
    record("rollback", data_restored_to_pre_upgrade=True, unchanged_independent_fixture=True)
    restored = call("restore", "--dump", dump["name"], "--confirm", "RESTORE", "--writers-quiesced",
                    effect=True, expected="RESTORED")
    require(restored["revision"] == backup["revision"] and restored["pre_restore"] != dump["name"],
            "restore revision or safety archive differs")
    check_active(VERSIONS[0])
    assert_marker(probe, "initial")
    require(secret_fingerprints() == initial_secrets, "restore changed original config or TLS")
    record("backup-restore", data_restored_to_backup=True, safety_backup_created=True,
           unchanged_independent_fixture=True)
