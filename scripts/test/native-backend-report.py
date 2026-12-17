"""Emit only aggregate native focused test evidence; raw reports stay private."""
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def summarize(path, code):
    cases = list(ET.parse(path).getroot().iter("testcase"))
    counts = dict(passed=0, skipped=0, failures=0, errors=0)
    for case in cases:
        states = [tag for tag in ("skipped", "failure", "error") if case.find(tag) is not None]
        if len(states) > 1:
            raise ValueError("ambiguous pytest outcome")
        counts[{"skipped": "skipped", "failure": "failures", "error": "errors"}.get(states[0] if states else "", "passed")] += 1
    passed = code == 0 and counts["passed"] > 0 and counts["failures"] == counts["errors"] == 0
    return {"scope": "native-backend-focused", "status": "PASS" if passed else "FAIL",
            "exit_code": code, **counts, "full_external_fixture_qualified": False,
            "formal_user_e2e_qualified": False}


if __name__ == "__main__":
    try:
        result = summarize(Path(sys.argv[1]), int(sys.argv[2]))
    except (OSError, ValueError, ET.ParseError):
        raise SystemExit("Native focused test evidence unavailable") from None
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
