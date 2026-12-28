"""Emit bounded native backend test evidence; raw reports stay private."""
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def summarize(path, code, mode="focused"):
    if mode not in {"focused", "smoke", "regression", "source", "runtime", "full"}:
        raise ValueError("unknown qualification scope")
    cases = list(ET.parse(path).getroot().iter("testcase"))
    counts = dict(passed=0, skipped=0, failures=0, errors=0)
    failed_cases = set()
    external = {key: dict(passed=0, skipped=0, failures=0, errors=0) for key in ("source", "runtime", "wiremock")}
    groups = {"test_source_adapter_e2e": "source", "test_external_runtime_e2e": "runtime", **dict.fromkeys(("test_wiremock_template_e2e", "test_e2e_regression_matrix", "test_e2e_syslog_delivery", "test_wiremock_integration"), "wiremock")}
    for case in cases:
        states = [tag for tag in ("skipped", "failure", "error") if case.find(tag) is not None]
        if len(states) > 1:
            raise ValueError("ambiguous pytest outcome")
        state = {"skipped": "skipped", "failure": "failures", "error": "errors"}.get(states[0] if states else "", "passed")
        counts[state] += 1
        module = case.get("classname", "").split(".")[-1]
        if module in groups:
            external[groups[module]][state] += 1
        if states and states[0] in {"failure", "error"}:
            # Never relay parameter values, exception messages or captured output.
            name = case.get("name", "").split("[", 1)[0]
            module = case.get("classname", "")
            if re.fullmatch(r"test_[A-Za-z0-9_]+", name) and re.fullmatch(r"(?:tests\.)?test_[A-Za-z0-9_]+", module):
                failed_cases.add(f"{module}::{name}")
    passed = (code == 0 and counts["passed"] > 0 and counts["failures"] == counts["errors"] == 0
              and (mode in {"focused", "full"} or counts["skipped"] == 0))
    complete_external = all(v["passed"] > 0 and v["skipped"] == v["failures"] == v["errors"] == 0 for v in external.values())
    if mode == "full":
        passed = passed and complete_external
    return {"scope": "native-backend-" + mode, "status": "PASS" if passed else "FAIL",
            "exit_code": code, **counts, "failed_cases": sorted(failed_cases)[:50], "external_cases": external, "full_external_fixture_qualified": bool(mode == "full" and passed and complete_external),
            "formal_user_e2e_qualified": False}


if __name__ == "__main__":
    try:
        if len(sys.argv) != 6:
            raise ValueError("missing checkout identity")
        checkout_sha, checkout_tree = sys.argv[4:6]
        if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (checkout_sha, checkout_tree)):
            raise ValueError("invalid checkout identity")
        result = summarize(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
        result.update(checkout_sha=checkout_sha, checkout_tree=checkout_tree)
    except (OSError, ValueError, ET.ParseError):
        raise SystemExit("Native backend test evidence unavailable") from None
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
