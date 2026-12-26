"""Bounded evidence for the real isolated PG restore contract only."""
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET


def summarize(path, exit_code, checkout_sha):
    if not re.fullmatch(r"[0-9a-f]{40}", checkout_sha):
        raise ValueError("invalid checkout identity")
    cases = list(ET.parse(path).getroot().iter("testcase"))
    expected_case = (len(cases) == 1 and
                     cases[0].get("classname") == "tests.test_native_backup_contract" and
                     cases[0].get("name") == "test_real_postgres_backup_and_empty_restore")
    if not expected_case:
        outcome = "case-mismatch"
    else:
        outcome = next((tag for tag in ("error", "failure", "skipped")
                        if cases[0].find(tag) is not None), "passed")
        if outcome == "passed" and exit_code != 0:
            outcome = "pytest-exit"
    passed = outcome == "passed"
    return {"scope": "native-private-postgres-restore", "checkout_sha": checkout_sha,
            "status": "PASS" if passed else "FAIL", "cases": len(cases),
            "outcome": outcome, "pytest_exit_code": exit_code,
            "installed_host_lifecycle_qualified": False, "release_authorized": False}


if __name__ == "__main__":
    try:
        if len(sys.argv) != 4:
            raise ValueError("invalid report arguments")
        result = summarize(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
    except (OSError, ValueError, ET.ParseError):
        raise SystemExit("Native restore evidence unavailable") from None
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
