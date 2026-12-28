"""Explicit exclusive numeric cursor contract for the shared HTTP runtime.

No new collector or checkpoint store. Validate raw events before processing
and derive the next position from the raw batch, not mapped fields.
"""
from dataclasses import dataclass
import re
from app.runtime.dataplane import find_values
from app.runtime.incremental_fetch import parse_incremental_fetch_config

SEMANTICS = "exclusive_numeric"
MAX_CURSOR = 2**53 - 1
PARAM = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
PATH = re.compile(r"\$(?:\.[A-Za-z_][A-Za-z0-9_-]*){1,16}")


class NumericCursorRejected(ValueError):
    def __init__(self):
        super().__init__("EXCLUSIVE_NUMERIC_CURSOR_CONTRACT_REJECTED")


@dataclass(frozen=True)
class NumericCursor:
    field_path: str
    parameter: str

    def position(self, checkpoint):
        if checkpoint is None or checkpoint == {}:
            return 0
        if type(checkpoint) is not dict:
            raise NumericCursorRejected()
        # Only our explicitly persisted canonical cursor is accepted.
        value = checkpoint.get("next_cursor")
        if type(value) is not int or not 0 <= value <= MAX_CURSOR:
            raise NumericCursorRejected()
        return value

    def values(self, events, *, after):
        if type(events) is not list:
            raise NumericCursorRejected()
        previous = after
        values = []
        for event in events:
            if type(event) is not dict:
                raise NumericCursorRejected()
            found = find_values(event, self.field_path)
            if len(found) != 1 or type(found[0]) is not int or not previous < found[0] <= MAX_CURSOR:
                raise NumericCursorRejected()
            previous = found[0]
            values.append(previous)
        return values

    def query(self, checkpoint):
        return self.parameter, self.position(checkpoint)


def numeric_cursor(config):
    raw = config.get("incremental_fetch") if isinstance(config,dict) else None
    if not isinstance(raw,dict) or "cursor_semantics" not in raw:
        return None
    if raw["cursor_semantics"] != SEMANTICS:
        raise NumericCursorRejected()
    effective = parse_incremental_fetch_config(config)
    path = effective.cursor_field
    params = config.get("params")
    if (set(raw) != {"strategy","cursor_field","cursor_semantics"}
            or effective.strategy != "cursor" or effective.tie_breaker_field is not None
            or type(path) is not str or not PATH.fullmatch(path)
            or raw["cursor_field"] != path or config.get("method") != "GET"
            or type(params) is not dict or len(params) != 1):
        raise NumericCursorRejected()
    parameter, template = next(iter(params.items()))
    if (type(parameter) is not str or not PARAM.fullmatch(parameter)
            or template != "{{checkpoint.next_cursor}}"
            or config.get("pagination") != {"type":"Cursor based","cursor_param":parameter}):
        raise NumericCursorRejected()
    return NumericCursor(path,parameter)
