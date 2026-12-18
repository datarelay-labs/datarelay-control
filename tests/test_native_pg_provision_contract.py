"""Dedicated cluster configuration and external admission contracts."""
from pathlib import Path
import importlib.util

import pytest

ROOT = Path(__file__).resolve().parents[1]
PG = ROOT / "packaging/native/postgres"
spec = importlib.util.spec_from_file_location("postgres_preflight", ROOT / "scripts/native-install/lib/postgres-preflight.py")
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def test_dedicated_cluster_confines_listener_and_credentials():
    conf = (PG / "drcontrol.conf").read_text()
    assert "listen_addresses = '127.0.0.1'" in conf
    assert "shared_preload_libraries = 'pg_stat_statements'" in conf
    assert "password_encryption = scram-sha-256" in conf
    hba = [line.split() for line in (PG / "pg_hba.conf").read_text().splitlines()
           if line.strip() and not line.startswith("#")]
    assert hba == [
        ["local", "all", "postgres", "peer"],
        ["host", "datarelay_control", "datarelay_control", "127.0.0.1/32", "scram-sha-256"],
    ]
    assert "create_main_cluster = false" in (PG / "createcluster-no-main.conf").read_text()


def test_bootstrap_sql_requires_restricted_role_and_precreates_extension():
    sql = (PG / "bootstrap.sql").read_text()
    assert "PASSWORD :'app_password'" in sql
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS" in sql
    assert sql.index("CREATE ROLE") < sql.index("CREATE DATABASE") < sql.index("CREATE EXTENSION")
    assert "OWNER datarelay_control" in sql
    assert "CREATE EXTENSION pg_stat_statements;" in sql


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value

    def one(self):
        return self.value

    def scalars(self):
        return self.value


class ReadOnlyFixture:
    def __init__(self, version=160016, role=(False, False, False), extension=True,
                 tables=0, revisions=(), capabilities=(True, True, False, "UTF8"), other_objects=0):
        self.values = [version, role, extension, tables, capabilities, other_objects,
                       bool(revisions), list(revisions)]

    def execute(self, statement):
        sql = str(statement).upper()
        assert sql.startswith(("SHOW ", "SELECT ")), sql
        return Result(self.values.pop(0))


@pytest.mark.parametrize("kwargs,expected", [
    ({}, True),
    ({"version": 150010}, False),
    ({"version": 170001}, False),
    ({"extension": False}, False),
    ({"tables": 1}, False),
    ({"other_objects": 1}, False),
    ({"capabilities": (False, True, False, "UTF8")}, False),
    ({"capabilities": (True, False, False, "UTF8")}, False),
    ({"capabilities": (True, True, True, "UTF8")}, False),
    ({"capabilities": (True, True, False, "LATIN1")}, False),
    ({"role": (True, True, True)}, True),
])
def test_external_admission_checks(kwargs, expected):
    report = preflight.inspect(ReadOnlyFixture(**kwargs))
    assert report["ok"] is expected
    assert bool(report["warnings"]) is bool(kwargs.get("role", (False,))[0])


def test_existing_reuse_requires_exact_revision():
    good = ReadOnlyFixture(tables=72, revisions=("expected",))
    bad = ReadOnlyFixture(tables=72, revisions=("wrong",))
    absent = ReadOnlyFixture(tables=1)
    assert preflight.inspect(good, expected_revision="expected")["ok"]
    assert not preflight.inspect(bad, expected_revision="expected")["ok"]
    assert not preflight.inspect(absent, expected_revision="expected")["ok"]
