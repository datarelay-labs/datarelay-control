"""Isolated PyO3 trial; never imported by production code."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

from app.runtime import copy_utils
from scripts.perf.cperf_route_cpu import measure

LIBRARY = Path(__file__).parent / "target/release/libcontrol_copy_poc.so"


def load_native():
    spec = importlib.util.spec_from_file_location("control_copy_poc", LIBRARY)
    if spec is None or spec.loader is None:
        raise RuntimeError("Build native experiment first")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def python_copy(value):
    # Independent fallback mirrors the current production contract, without patch recursion.
    if isinstance(value, dict):
        return {key: python_copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [python_copy(item) for item in value]
    return value


def enable_experiment():
    native = load_native()
    original = copy_utils.copy_json_value

    def candidate(value):
        result = native.try_copy_json(value)
        return python_copy(value) if result is None else result

    # Only in this explicit experiment process, replace already-imported aliases.
    for name, module in list(sys.modules.items()):
        if name.startswith("app.") and getattr(module, "copy_json_value", None) is original:
            module.copy_json_value = candidate
    return candidate


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["python", "rust"], required=True)
    parser.add_argument("--iterations", type=int, default=11)
    parser.add_argument("--events", type=int, default=40)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not (1 <= args.iterations <= 100 and 1 <= args.events <= 500):
        parser.error("Unbounded workload")
    if args.mode == "rust":
        enable_experiment()
    rows = [measure(size, args.events, routes, args.iterations, True)
            for size in ("small", "medium", "large") for routes in (1, 2, 5)]
    args.output.write_text(json.dumps({"mode": args.mode, "rows": rows}, indent=2) + "\n")


if __name__ == "__main__":
    main()
