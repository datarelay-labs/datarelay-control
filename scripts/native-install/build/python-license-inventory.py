#!/usr/bin/env python3
"""Read license metadata from the exact installed runtime distributions.

PEP 639 License-Expression takes priority over legacy License and classifiers.
Unknown metadata is reported, never replaced with an assumed license.
"""
import importlib.metadata as metadata
import json


def inventory():
    rows = []
    for dist in metadata.distributions():
        m = dist.metadata
        name = m["Name"]
        if name.lower() in {"pip", "setuptools", "wheel"}:
            continue
        expression = m.get("License-Expression")
        legacy = (m.get("License") or "").strip()
        classifiers = [
            c for c in (m.get_all("Classifier") or []) if c.startswith("License ::")
        ]
        if expression:
            license_value, source = expression, "License-Expression"
        elif legacy and legacy.upper() not in {"UNKNOWN", "NONE", "N/A"}:
            license_value, source = legacy, "License"
        elif classifiers:
            license_value, source = "; ".join(classifiers), "Classifier"
        else:
            license_value, source = None, None
        rows.append({
            "name": name, "version": dist.version, "license": license_value,
            "license_metadata_source": source, "license_files": m.get_all("License-File") or [],
        })
    return sorted(rows, key=lambda row: row["name"].lower())


if __name__ == "__main__":
    print(json.dumps(inventory(), indent=2, ensure_ascii=False))
