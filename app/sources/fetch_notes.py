"""What a source fetch left out, told to the run that asked for it.

Adapters return events only. A file or object that could not be read, or a backfill window with more
content than one fetch may return, is noted here so that the run can report it instead of dropping it silently.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime

MAX_SKIPPED_NOTES = 50


@dataclass(slots=True)
class FetchNotes:
    skipped: list[dict[str, str]] = field(default_factory=list)
    skipped_count: int = 0
    # Backfill: later content of the window starts at this time and was not fetched.
    more_from: datetime | None = None
    # Backfill: the window holds more than one fetch may return and cannot be continued by time.
    row_limit_reached: int | None = None


_current: ContextVar[FetchNotes | None] = ContextVar("source_fetch_notes", default=None)


@contextmanager
def collect_fetch_notes() -> Iterator[FetchNotes]:
    notes = FetchNotes()
    token = _current.set(notes)
    try:
        yield notes
    finally:
        _current.reset(token)


def note_skipped(item: str, reason: str) -> None:
    notes = _current.get()
    if notes is None:
        return
    notes.skipped_count += 1
    if len(notes.skipped) < MAX_SKIPPED_NOTES:
        notes.skipped.append({"item": item, "reason": reason})


def note_more_from(moment: datetime) -> None:
    notes = _current.get()
    if notes is not None:
        notes.more_from = moment


def note_row_limit(limit: int) -> None:
    notes = _current.get()
    if notes is not None:
        notes.row_limit_reached = int(limit)


def skipped_lines_reason(line_numbers: list[int], *, empty: bool) -> str:
    """Plain words for the lines of one file that are no JSON objects."""

    shown = ", ".join(str(n) for n in line_numbers[:5])
    more = f" and {len(line_numbers) - 5} more" if len(line_numbers) > 5 else ""
    noun = "line" if len(line_numbers) == 1 else "lines"
    result = "nothing was read from it" if empty else "the other lines were read"
    return f"not valid JSON objects in {noun} {shown}{more}; {result}"


def source_items_skipped_message(notes: FetchNotes) -> str:
    noun = "file" if notes.skipped_count == 1 else "files"
    shown = "; ".join(f"{entry['item']}: {entry['reason']}" for entry in notes.skipped[:3])
    more = f"; and {notes.skipped_count - 3} more" if notes.skipped_count > 3 else ""
    return f"{notes.skipped_count} source {noun} could not be read completely. {shown}{more}"
