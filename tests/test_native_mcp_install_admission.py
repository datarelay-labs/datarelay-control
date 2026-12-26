"""Native MCP admission contracts, private files and controlled DB adapter only."""
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_mcp_admission as admission
import install_transaction as tx
import install_database as database

SPEC = importlib.util.spec_from_file_location("mcp_admission_verifier", ROOT / "scripts/native-install/lib/verify-bundle.py")
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)
REV = "fixture_head"


@pytest.mark.parametrize("name,port,expected", [
    ("control.example", 443, "https://control.example"),
    ("control.example", 18443, "https://control.example:18443"),
    ("127.0.0.1", 18443, "https://127.0.0.1:18443"),
    ("_", 443, None), ("*.example", 443, None), ("host.", 443, None),
    ("Host", 443, None), ("host:443", 443, None), ("host/path", 443, None),
    ("host", 0, None), ("host", True, None)])
def test_canonical_authority(name, port, expected):
    plan = {"server_name": name, "https_port": port}
    if expected is None:
        with pytest.raises(ValueError):
            admission.https_issuer(plan)
    else:
        assert admission.https_issuer(plan) == expected


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    payload = tmp_path / "payload"
    release = tmp_path / "1.0.0"
    payload.mkdir()
    release.mkdir()
    for prefix in ("release", "scripts"):
        for rel in verifier.MCP_ARTIFACTS:
            path = payload / prefix / "packaging/native/mcp" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
    for rel in ("frontend-dist/mcp-consent.html", "release/frontend/dist/mcp-consent.html"):
        path = payload / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("consent")
    (payload / "runtime.lock.txt").write_text("mcp==2.3.0 --hash=sha256:" + "a"*64 + "\n")
    report = payload / "sbom/component-inventory-validation.json"
    report.parent.mkdir()
    report.write_text(json.dumps({"test_only": False, "component_inventory_qualified": True,
                                  "python_lock_coverage": True}))
    def inventory(root):
        (root / "SHA256SUMS").write_text("".join(
            hashlib.sha256(p.read_bytes()).hexdigest()+"  "+p.relative_to(root).as_posix()+"\n"
            for p in sorted(root.rglob("*")) if p.is_file() and p != root / "SHA256SUMS"))
    inventory(payload / "release")
    inventory(payload)
    (release / "SHA256SUMS").write_bytes((payload / "release/SHA256SUMS").read_bytes())
    profile = verifier.runtime_profile(payload)
    doc = {**profile, "version": release.name, "artifact_sha256": "b"*64}
    plan = {**profile, "server_name": "control.example", "https_port": 18443}
    config = tmp_path / "native-mcp.json"
    config.write_text('{"enabled":true}')
    config.chmod(0o600)
    env = {"APP_ENV": "production", "REQUIRE_AUTH": "true", "AUTH_DEV_HEADER_TRUST": "false",
           "DATABASE_URL": "postgresql://fixture:private-test@localhost:55433/fixture_catalog"}
    monkeypatch.setattr(database, "read_config", lambda *a: dict(env))
    calls = []
    def command(release, config, args, **kw):
        calls.append((args, kw))
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "configuration_sha256": hashlib.sha256(kw["data"].encode()).hexdigest(),
            "issuer": "https://control.example:18443", "catalog": "fixture_catalog",
            "role": "fixture", "revision": REV, "schema_version": 1,
            "database_oid": 42, "server_version": 160016}))
    monkeypatch.setattr(database, "app_command", command)
    kwargs = dict(release=release, payload=payload, doc=doc, plan=plan,
        expected_tree_sha256="c"*64, config=tmp_path / "product.env",
        operator_config=config, expected_revision=REV, verifier=verifier,
        sealed_tree_digest=lambda path:"c"*64)
    return kwargs, env, calls


def test_read_only_admission_binding(prepared):
    kwargs, env, calls = prepared
    result = admission.admit(**kwargs)
    assert result["installation_authorized"] is False
    assert result["runtime_profile"] == "mcp"
    assert result["database_oid"] == 42
    assert result["artifact_sha256"] == kwargs["doc"]["artifact_sha256"]
    assert result["configuration_sha256"] == hashlib.sha256(kwargs["operator_config"].read_bytes()).hexdigest()
    assert len(calls) == 1
    args, options = calls[0]
    assert args[:2] == ["-m", "app.native_mcp.install_admission"]
    assert options["expected_values"] == env
    assert "private-test" not in json.dumps(result)
    assert "private-test" not in " ".join(args)
    assert str(kwargs["operator_config"]) not in args
    assert "--apply" not in args


@pytest.mark.parametrize("case", ["wrong-seal", "wrong-profile", "wrong-release", "bad-issuer",
    "mode", "link", "auth", "override", "bad-db", "drift", "wrong-revision", "wrong-catalog",
    "failed-command", "extra-output", "changed-env", "changed-input"])
def test_refuse_before_or_after_read_only_adapter(prepared, monkeypatch, case):
    kwargs, env, calls = prepared
    original = database.app_command
    path = kwargs["operator_config"]
    if case == "wrong-seal":
        kwargs["expected_tree_sha256"] = "d"*64
    elif case == "wrong-profile":
        kwargs["plan"]["runtime_profile_lock_sha256"] = "d"*64
    elif case == "wrong-release":
        (kwargs["release"] / "SHA256SUMS").write_text("different")
    elif case == "bad-issuer":
        kwargs["plan"]["server_name"] = "_"
    elif case == "mode":
        path.chmod(0o644)
    elif case == "link":
        target = path.with_name("target")
        path.rename(target)
        path.symlink_to(target)
    elif case == "auth":
        env["REQUIRE_AUTH"] = "false"
    elif case == "override":
        env["GDC_HOST_DATABASE_URL"] = env["DATABASE_URL"]
    elif case in ("bad-db", "wrong-revision", "wrong-catalog", "failed-command", "extra-output",
                  "drift", "changed-env", "changed-input"):
        def command(*args, **kw):
            result = original(*args, **kw)
            data = json.loads(result.stdout)
            if case == "bad-db":
                data["server_version"] = 150001
            elif case == "wrong-revision":
                data["revision"] = "wrong"
            elif case == "wrong-catalog":
                data["catalog"] = "wrong"
            elif case == "failed-command":
                result.returncode = 2
            elif case == "extra-output":
                data["unexpected"] = "secret"
            elif case == "drift":
                path.write_text("changed")
            elif case == "changed-env":
                env["REQUIRE_AUTH"] = "false"
            elif case == "changed-input":
                (kwargs["payload"] / "runtime.lock.txt").write_text("changed")
            result.stdout = json.dumps(data)
            return result
        monkeypatch.setattr(database, "app_command", command)
    with pytest.raises((ValueError, OSError, tx.RecoveryRequired)):
        admission.admit(**kwargs)
    if case in ("wrong-seal", "wrong-profile", "wrong-release", "bad-issuer", "mode", "link", "auth", "override"):
        assert not calls


def test_native_command_pins_env_and_transfers_stdin(monkeypatch, tmp_path):
    values = {"DATABASE_URL": "postgresql://fixture:secret@localhost/db"}
    monkeypatch.setattr(database, "read_config", lambda *a: values)
    monkeypatch.setattr(database.os, "geteuid", lambda: 1000)
    seen = []
    monkeypatch.setattr(database, "process", lambda *a, **kw: seen.append((a, kw)))
    with pytest.raises(ValueError, match="changed"):
        database.app_command(tmp_path, tmp_path, ["-m", "fixture"], expected_values={})
    assert not seen
    database.app_command(tmp_path, tmp_path, ["-m", "fixture"], data="config", expected_values=values)
    assert seen[0][1]["data"] == "config"
    assert seen[0][1]["env"]["DATABASE_URL"] == values["DATABASE_URL"]
    assert "secret" not in " ".join(seen[0][0][0])


@pytest.mark.parametrize("case", ["ready", "pending", "signature", "wrong-bundle", "wrong-payload", "wrong-path", "authorized"])
def test_prepared_host_admission_requires_complete_exact_receipt(prepared, monkeypatch, case):
    import install_host as host
    kwargs, env, calls = prepared
    kwargs["doc"]["manifest_sha256"] = "e"*64
    doc = kwargs["doc"]
    receipt = {**doc, "status": "PREPARED", "phase": "complete", "installation_authorized": False,
               "canonical": {"signature_verified": True}, "release_path": str(kwargs["release"]),
               "release_tree_sha256": kwargs["expected_tree_sha256"],
               "payload_inventory_sha256": verifier.hash_file(kwargs["payload"] / "SHA256SUMS")}
    if case == "pending":
        receipt["status"] = "PREPARING"
    elif case == "signature":
        receipt["canonical"]["signature_verified"] = False
    elif case == "wrong-bundle":
        receipt["artifact_sha256"] = "d"*64
    elif case == "wrong-payload":
        receipt["payload_inventory_sha256"] = "d"*64
    elif case == "wrong-path":
        receipt["release_path"] = "/unexpected"
    elif case == "authorized":
        receipt["installation_authorized"] = True
    monkeypatch.setattr(host.prepare, "sealed_tree_digest", kwargs["sealed_tree_digest"])
    def invoke():
        return host.admit_prepared_mcp(kwargs["release"], kwargs["payload"], doc, kwargs["plan"], receipt,
            config=kwargs["config"], operator_config=kwargs["operator_config"], expected_revision=REV)
    if case == "ready":
        assert invoke()["database_oid"] == 42
        assert len(calls) == 1
    else:
        with pytest.raises(tx.RecoveryRequired, match="receipt"):
            invoke()
        assert not calls
