"""Turn taking for webhook posts that reach a Stream while it is still processing (BFS F-1602).

A Stream runs one batch at a time. A polled source simply tries again at its next interval, but a webhook
event exists only in the request that carries it, so a post that arrives during a run waits for its turn.
The wait is bounded in time and in the number of waiting posts; past either limit the sender is told to retry.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

MAX_WAIT_SECONDS = 20.0
MAX_WAITING_POSTS = 64
RETRY_AFTER_SECONDS = 5
_POLL_SECONDS = 0.02


class NoTurn(Exception):
    """The Stream stayed busy for the whole wait, or too many posts are waiting already."""


@dataclass
class _Queue:
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


_guard = threading.Lock()
_queues: dict[int, _Queue] = {}
_waiting = 0


def _enter(stream_id: int) -> _Queue:
    global _waiting
    with _guard:
        if _waiting >= MAX_WAITING_POSTS:
            raise NoTurn
        _waiting += 1
        queue = _queues.setdefault(stream_id, _Queue())
        queue.users += 1
        return queue


def _leave(stream_id: int, queue: _Queue) -> None:
    global _waiting
    with _guard:
        _waiting -= 1
        queue.users -= 1
        if queue.users == 0:
            _queues.pop(stream_id, None)


def waiting_posts() -> int:
    """Posts that hold or wait for a turn in this process."""

    with _guard:
        return _waiting


@contextmanager
def turn(stream_id: int, *, busy: Callable[[int], bool]) -> Iterator[Callable[[], None]]:
    """Hold this process's turn on a Stream; yields a function that waits until no run is active.

    Runs started elsewhere (Run Now, the scheduler, another API process) are only visible through ``busy``,
    so the caller waits again and retries when such a run gets in between.
    """

    deadline = time.monotonic() + MAX_WAIT_SECONDS
    queue = _enter(stream_id)
    try:
        if not queue.lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise NoTurn
        try:

            def wait_until_free() -> None:
                while True:
                    if time.monotonic() >= deadline:
                        raise NoTurn
                    if not busy(stream_id):
                        return
                    time.sleep(_POLL_SECONDS)

            yield wait_until_free
        finally:
            queue.lock.release()
    finally:
        _leave(stream_id, queue)
