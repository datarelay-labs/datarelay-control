"""Shared structural limits for the bounded discovery sample pipeline."""
from __future__ import annotations

import json
import math

MAX_SAMPLE_BYTES = 128 * 1024
MAX_NODES = 4000
MAX_DEPTH = 12


class SampleStructureRejected(ValueError):
    def __init__(self):
        super().__init__("DISCOVERY_SAMPLE_STRUCTURE_REJECTED")


def validate_sample_structure(root):
    if type(root) not in (dict, list):
        raise SampleStructureRejected()
    # Bound the parsed structure before calling legacy recursive analysis.
    # This is not a replacement for a byte limit enforced on HTTP transport.
    stack = [(root, 0)]
    visited = text_bytes = 0
    while stack:
        value, depth = stack.pop()
        visited += 1
        if visited > MAX_NODES or depth > MAX_DEPTH:
            raise SampleStructureRejected()
        if type(value) is dict:
            if len(value) > MAX_NODES - visited - len(stack):
                raise SampleStructureRejected()
            for key, child in value.items():
                if type(key) is not str or len(key) > 256:
                    raise SampleStructureRejected()
                text_bytes += len(key.encode("utf-8", errors="replace"))
                stack.append((child, depth + 1))
        elif type(value) is list:
            if len(value) > MAX_NODES - visited - len(stack):
                raise SampleStructureRejected()
            stack.extend((child, depth + 1) for child in value)
        elif type(value) is str:
            if len(value) > MAX_SAMPLE_BYTES:
                raise SampleStructureRejected()
            text_bytes += len(value.encode("utf-8", errors="replace"))
        elif type(value) is int:
            if value.bit_length() > 128:
                raise SampleStructureRejected()
        elif type(value) is float:
            if not math.isfinite(value):
                raise SampleStructureRejected()
        elif value is not None and type(value) is not bool:
            raise SampleStructureRejected()
        if text_bytes > MAX_SAMPLE_BYTES:
            raise SampleStructureRejected()
    try:
        size = len(json.dumps(root, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":")).encode("ascii"))
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise SampleStructureRejected() from None
    if size > MAX_SAMPLE_BYTES:
        raise SampleStructureRejected()
    return root


def parse_bounded_json(data: bytes):
    """Reject ambiguous or excessively nested JSON before product preview."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise SampleStructureRejected()
            result[key] = value
        return result

    try:
        if type(data) is not bytes or len(data) > MAX_SAMPLE_BYTES:
            raise SampleStructureRejected()
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
        return validate_sample_structure(value)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise SampleStructureRejected() from None
