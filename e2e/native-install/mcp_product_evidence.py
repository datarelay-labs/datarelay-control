"""Private exact-candidate product qualification; never a release or host install.

Called only after the existing native PostgreSQL fixture has verified its
private cluster identity, restricted owner and freshly migrated test catalog.
"""
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

CASES = {
    "test_installed_native_listener[http]",
    "test_installed_native_listener[native-tls]",
    "test_sdk_operator_creates_and_discovers_disabled_topology",
    "test_real_login_provider_connector_discovery_topology[run-once]",
    "test_real_login_provider_connector_discovery_topology[scheduled]",
    "test_real_login_provider_connector_discovery_topology[cursor]",
    "test_real_login_provider_connector_discovery_topology[credential-tcp]",
    "test_approval_and_session_revocation",
    "test_real_sdk_binding_and_topology_update",
    "test_local_host_sdk_wire_review_and_discovery",
    "test_one_stream_raw_normalized_migration",
    "test_oauth_wire_to_resource_catalog[False]",
    "test_oauth_wire_to_resource_catalog[True]",
}
FILES = ("test_installed_listener.py", "test_configuration_wire.py", "test_product_effects.py",
         "test_oauth_wire.py::test_oauth_wire_to_resource_catalog")


HANDOFF_CASE = "test_real_public_handoff_run_once"
HANDOFF_TARGET = "https://jsonplaceholder.typicode.com/posts"


def handoff_receipt(observation):
    """Only the fixed public fake-data fixture; input is untrusted metadata."""
    if not observation:
        return None
    if type(observation) is not str or not re.fullmatch(r"[a-f0-9]{64}:[a-f0-9]{64}", observation):
        raise ValueError("invalid fixed public fixture observation")
    wire, content = observation.split(":")
    base = HANDOFF_TARGET.rsplit("/", 1)[0]
    return ({"connector": {"name": "JSONPlaceholder public test source", "base_url": base},
             "endpoint": "/posts", "documentation": {"document_url": base + "/",
             "request_url": HANDOFF_TARGET, "method": "GET", "auth_type": "no_auth"},
             "connectivity": {"target_url": HANDOFF_TARGET, "managed_host": "dev-drcontrol",
             "http_status": 200, "records": 100, "response_sha256": wire}}, content)


def summarize(path, exit_code, *, handoff=False):
    expected = CASES | ({HANDOFF_CASE} if handoff else set())
    entries = ET.parse(path).getroot().iter("testcase")
    cases = {}
    diagnostics = {}
    for entry in entries:
        name = entry.get("name")
        if name not in expected or name in cases:
            raise ValueError("unexpected or duplicate MCP product test")
        cases[name] = next((kind.upper() for kind in ("error", "failure", "skipped")
                            if entry.find(kind) is not None), "PASS")
        if cases[name] != "PASS":
            node = entry.find(cases[name].lower())
            diagnostic = ((node.get("message") or "") + "\n" + (node.text or "")).lower()
            # Fixed categories only: no exception message, URI, traceback,
            # identifiers, test data or other arbitrary text leaves the runner.
            rules = (("DB_PRIVILEGE", ("insufficientprivilege", "permission denied", "must be a superuser")),
                     ("DB_CONNECTION", ("operationalerror", "connection refused")),
                     ("DB_SCHEMA", ("undefinedtable", "undefinedcolumn")),
                     ("IMPORT_FAILURE", ("modulenotfounderror", "importerror")),
                     ("ASSERTION", ("assertionerror",)))
            diagnostics[name] = next((category for category, markers in rules
                                      if any(marker in diagnostic for marker in markers)), "OTHER")
    passed = exit_code == 0 and set(cases) == expected and all(s == "PASS" for s in cases.values())
    return {"status": "PASS" if passed else "FAIL", "expected": len(expected),
            "passed": sum(s == "PASS" for s in cases.values()),
            "cases": dict(sorted(cases.items())), "diagnostic_categories": dict(sorted(diagnostics.items())),
            "exit_code": exit_code,
            "public_handoff_fixture_qualified": handoff and cases.get(HANDOFF_CASE) == "PASS" and passed,
            "signed_install_qualified": False, "external_ai_client_qualified": False,
            "public_write_qualified": False, "formal_user_e2e_qualified": False}


def run_product(root, evidence, frontend, environment, *, password):
    frontend = frontend.resolve(strict=True)
    if not all((frontend / name).is_file() for name in ("index.html", "mcp-consent.html")):
        raise ValueError("exact frontend build required")
    env = dict(environment, CONTROL_MCP_E2E_FRONTEND_DIST=str(frontend),
               GDC_ENABLE_IN_PROCESS_SCHEDULER="false",
               TEST_DATABASE_URL=environment["DATABASE_URL"],
               GDC_STREAM_RUN_LOCK_DIR=str(evidence / "stream-locks"),
               PYTHONDONTWRITEBYTECODE="1")
    # Do not inherit an arbitrary receipt path or digest from the runner.
    env.pop("GDC_MCP_LIVE_HANDOFF_RECEIPT", None)
    env.pop("GDC_MCP_HANDOFF_CONTENT_SHA256", None)
    fixture = handoff_receipt(env.pop("DRC_MCP_HANDOFF_OBSERVATION", ""))
    files = FILES
    if fixture is not None:
        receipt, content_sha256 = fixture
        path = evidence / "public-handoff-receipt.json"
        path.write_text(json.dumps(receipt) + "\n")
        env.update(GDC_MCP_LIVE_HANDOFF_RECEIPT=str(path), GDC_MCP_HANDOFF_CONTENT_SHA256=content_sha256)
        files += ("test_cross_product_live.py",)
    (evidence / "stream-locks").mkdir(mode=0o700)
    xml = evidence / "private-junit.xml"
    result = subprocess.run([sys.executable, "-m", "pytest", "--noconftest", "-q", "-c", "/dev/null",
        "--junitxml", str(xml), *[str(root / "tools/native_mcp_probe" / f) for f in files]],
        cwd=root, env=env, capture_output=True, text=True, timeout=600)
    # Keep diagnostic output private within the disposable runner, no artifact upload.
    (evidence / "private-product.log").write_text((result.stdout + result.stderr).replace(password, "[redacted]"))
    report = summarize(xml, result.returncode, handoff=fixture is not None)
    report["commit"] = os.environ.get("GITHUB_SHA", "")
    (evidence / "product-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    if report["status"] != "PASS":
        raise RuntimeError("MCP product fixture did not pass every required case")
