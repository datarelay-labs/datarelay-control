"""Reproduce exact original C-PERF runtime modules in an isolated pytest process.

All other modules and the test harness are the current checkout. Never deploy
this driver or run against a shared database; pytest's test-catalog guard applies.
"""
from __future__ import annotations

import importlib.abc
import importlib.util
import subprocess
import sys

BASELINE = "0cdea717db6c53de90b9d809e8862814cde3f76e"
MODULES = (
    "app.dynamic_routing.dynamic_routing_service",
    "app.mappers.mapper",
    "app.mappers.pass_through",
    "app.parsers.event_extractor",
    "app.parsers.jsonpath_parser",
)


class BaselineLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self):
        self.loaded = set()
        self.sources = {
            name: subprocess.check_output(
                ["git", "show", f"{BASELINE}:{name.replace('.', '/')}.py"]
            )
            for name in MODULES
        }

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.sources:
            return importlib.util.spec_from_loader(fullname, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        name = module.__name__
        exec(compile(self.sources[name], f"{BASELINE}:{name}", "exec"), module.__dict__)
        self.loaded.add(name)


def main():
    # Require a clean import boundary rather than replacing already-imported aliases.
    assert not set(MODULES).intersection(sys.modules)
    loader = BaselineLoader()
    sys.meta_path.insert(0, loader)
    import pytest

    result = pytest.main(sys.argv[1:])
    assert loader.loaded == set(MODULES), loader.loaded
    print("CPERF_BASELINE_MODULES=" + ",".join(sorted(loader.loaded)))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
