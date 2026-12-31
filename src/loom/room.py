"""How much of a lake reads may hold in memory: one of them, and all of them together."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, TypeVar

from .catalog.base import ScanTooLarge

T = TypeVar("T")

SMALL_SCAN = 10_000_000
"""The bytes a read may load without counting as a large one. Room for thousands of rows, so for what
an exact filter finds, and little enough that dozens of these at once do not matter."""


class Room:
    """What one read may load, over every table it touches. None is no limit.

    With `places`, it begins as `SMALL_SCAN` and becomes `most` once the read has one of them."""

    def __init__(self, most: int | None, places: threading.BoundedSemaphore | None, placed: bool = False) -> None:
        self.most, self.used, self.placed = most, 0, placed
        self._places = None if most is None or most <= SMALL_SCAN else places
        self._lock, self._refused = threading.Lock(), False

    def limits(self) -> dict[str, Any]:
        """For `scan` and `changed_rows`. Only what is needed, so a catalog that has never heard of
        these still works where they are not set."""
        if self.most is None:
            return {}
        if self._places is None or self.placed:
            return {"max_bytes": self._left(self.most)}
        return {"max_bytes": self._left(SMALL_SCAN), "more": self._more}

    def _left(self, whole: int) -> int:
        return max(whole - self.used, 0)

    def _more(self) -> int:
        # Asked by the threads that decode files, which every read shares. So it may not wait here.
        with self._lock:
            # Once refused, always refused: another thread may already be giving this read up.
            if not self.placed and not self._refused:
                self.placed = self._places.acquire(blocking=False)
                self._refused = not self.placed
            return self._left(self.most if self.placed else SMALL_SCAN)


def read_within(
    read: Callable[[Room], T], most: int | None, places: threading.BoundedSemaphore | None = None
) -> T:
    """What `read` returns, waiting for one of `places` if it is a large one and all are taken.

    Nobody can tell beforehand how much a filter leaves. So every read starts as a small one, takes a
    place on the way if there is one, and otherwise is given up and begun again when there is. That
    can cost a second reading. In return, a read that waits holds nothing: it cannot block one that
    has a place, and small ones pass it."""
    room = Room(most, places)
    try:
        return read(room)
    except ScanTooLarge:
        if places is None or room.placed or most is None or most <= SMALL_SCAN:
            raise
        # and not again from in here, where the error would keep what was read in memory
    finally:
        if room.placed:
            places.release()
    with places:
        return read(Room(most, places, placed=True))
