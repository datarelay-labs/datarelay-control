"""Verify existing Control license metadata and bundled license bytes."""
import importlib.metadata as metadata
from pathlib import Path
import sys

EXPRESSION="LicenseRef-DataRelay-Source-Available-1.0"


def verify(distribution, expected):
    m=distribution.metadata
    if m.get("License-Expression")!=EXPRESSION or m.get_all("License-File")!=["LICENSE"]:
        raise ValueError("Control wheel license metadata differs")
    paths=[p for p in distribution.files or [] if p.parts[-2:]==("licenses","LICENSE")
           and len(p.parts)==3 and p.parts[0].endswith(".dist-info")]
    if len(paths)!=1 or distribution.locate_file(paths[0]).read_bytes()!=expected:
        raise ValueError("Control wheel license file differs")


if __name__=="__main__":
    verify(metadata.distribution("datarelay-dataplane"),Path(sys.argv[1]).read_bytes())
    print("CONTROL_WHEEL_LICENSE=PASS")
