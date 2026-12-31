"""`engine.options.large_scans`: large reads wait for each other, and small ones for nobody."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from loom.catalog.base import ScanTooLarge
from loom.config import EngineConfig
from loom.room import SMALL_SCAN, Room, read_within

WAIT = 10
"""Seconds before a read gives up on the others. Only ever reached by a test that is failing."""


class Reads:
    """Reads that load `size` bytes, and stay until they are let go."""

    def __init__(self) -> None:
        self.lock, self.go, self.started = threading.Lock(), threading.Event(), threading.Semaphore(0)
        self.running = self.most = self.begun = 0

    def of(self, size: int):
        def read(room: Room) -> int:
            with self.lock:
                self.begun += 1
            limits = room.limits()
            if size > limits["max_bytes"] and ("more" not in limits or size > limits["more"]()):
                raise ScanTooLarge("too large")
            if size <= SMALL_SCAN:
                return size
            with self.lock:
                self.running += 1
                self.most = max(self.most, self.running)
            self.started.release()
            assert self.go.wait(WAIT)
            with self.lock:
                self.running -= 1
            return size

        return read


def test_large_reads_take_turns_and_small_ones_pass_them():
    reads, places = Reads(), threading.BoundedSemaphore(2)
    with ThreadPoolExecutor(8) as pool:
        large = [pool.submit(read_within, reads.of(SMALL_SCAN * 2), SMALL_SCAN * 4, places) for _ in range(6)]
        assert reads.started.acquire(timeout=WAIT) and reads.started.acquire(timeout=WAIT)
        # Both places are taken for as long as nobody lets go, and this one answers all the same.
        assert pool.submit(read_within, reads.of(5), SMALL_SCAN * 4, places).result(WAIT) == 5
        reads.go.set()
        assert [one.result(WAIT) for one in large] == [SMALL_SCAN * 2] * 6
    assert reads.most == 2
    # The two that found a place went on, and each of the others began again once.
    assert reads.begun == 2 + 4 * 2 + 1


def test_a_read_that_fails_gives_its_place_back():
    places = threading.BoundedSemaphore(1)
    for _ in range(3):
        with pytest.raises(ScanTooLarge):
            read_within(Reads().of(SMALL_SCAN * 5), SMALL_SCAN * 4, places)
    assert places.acquire(blocking=False)


@pytest.mark.parametrize(("most", "places"), [(None, 1), (SMALL_SCAN * 4, None), (SMALL_SCAN, 1)])
def test_without_a_limit_or_places_it_is_read_once(most, places):
    seen = []
    read_within(lambda room: seen.append(room.limits()), most, places and threading.BoundedSemaphore(places))
    assert seen == [{} if most is None else {"max_bytes": most}]


def test_the_places_and_the_room_are_for_the_whole_read():
    """Two tables of one read share both, also when the second is what makes it large."""
    places = threading.BoundedSemaphore(1)

    def read(room: Room) -> tuple[int, int, int]:
        room.used += SMALL_SCAN - 1
        limits = room.limits()
        first, grown = limits["max_bytes"], limits["more"]()
        room.used += SMALL_SCAN
        assert not places.acquire(blocking=False)
        return first, grown, room.limits()["max_bytes"]

    assert read_within(read, SMALL_SCAN * 4, places) == (1, SMALL_SCAN * 3 + 1, SMALL_SCAN * 2 + 1)
    assert places.acquire(blocking=False)


def test_a_read_that_was_refused_a_place_stays_refused():
    """Its threads ask one by one, and those that were refused have given up by then."""
    places = threading.BoundedSemaphore(1)
    with places:
        limits = Room(SMALL_SCAN * 4, places).limits()
        assert limits["more"]() == SMALL_SCAN
    assert limits["more"]() == SMALL_SCAN and places.acquire(blocking=False)


@pytest.fixture
def counted(seeded, monkeypatch):
    """The seeded project served with one place, where anything over 100 bytes is large."""
    pytest.importorskip("mcp", reason="needs the [mcp] extra")
    from loom.mcp.server import build_server

    monkeypatch.setattr("loom.room.SMALL_SCAN", 100)
    _, ontology, config = seeded
    options = {"max_scan": "10MB", "large_scans": 1}
    server, _ = build_server(
        ontology, replace(config, engine=EngineConfig(options=options), mcp=replace(config.mcp, events=True))
    )
    return server


def test_a_search_waits_for_a_place_and_a_lookup_does_not(counted):
    place = counted.feed.large  # the engine's own, so the feed and searches share it
    with ThreadPoolExecutor(2) as pool:
        with place:
            search = pool.submit(counted.call, "list_order", {})
            text, is_error = pool.submit(counted.call, "get_customer", {"key": "c1"}).result(WAIT)
            assert not is_error and '"c1"' in text
            assert not search.done()
        text, is_error = search.result(WAIT)
    assert not is_error and '"count"' in text
