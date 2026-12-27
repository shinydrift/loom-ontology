"""What a running server says about itself: a line per call, counters, and whether it is up.

None of it holds data. A line names the tool, how it ended and how long it took, and never an
argument, a result or a caller: those would make the log a second copy of the lake that no policy
governs. Who changed what is the edit log's to say. The one exception is a crash, whose line carries
the error's own words, because a crash nobody can read about is one nobody can fix.

The metrics are written out by hand in Prometheus' text format. It is a few lines, and a client
library would be a dependency of every deployment for the sake of the ones that scrape."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

HEALTH_PATH, READY_PATH, METRICS_PATH = "/healthz", "/readyz", "/metrics"

BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
READY_TTL = 5.0
"""Seconds a readiness answer is reused, so that asking costs the catalog next to nothing."""


def _stderr(line: str) -> None:
    # One write, so lines from two threads cannot land inside each other.
    try:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):  # nobody is reading any more, which is no reason to fail a call
        pass


class Telemetry:
    """Shared by every call, so every method takes the lock."""

    def __init__(self, log: bool = False, write: Callable[[str], None] = _stderr) -> None:
        self.log = log
        self._write = write
        self._lock = threading.Lock()
        self._calls: Counter[tuple[str, str]] = Counter()
        self._buckets: Counter[tuple[str, float]] = Counter()
        self._seconds: Counter[str] = Counter()
        self._rejected: Counter[int] = Counter()
        self._running = 0

    @contextmanager
    def call(self, tool: str):
        """Time one call. The caller sets `outcome` on what it is given, and `error` for a bug."""
        seen: dict[str, str] = {"outcome": "error"}
        with self._lock:
            self._running += 1
        started = time.monotonic()
        try:
            yield seen
        finally:
            took = time.monotonic() - started
            with self._lock:
                self._running -= 1
                self._calls[tool, seen["outcome"]] += 1
                self._seconds[tool] += took
                for bound in BUCKETS:
                    self._buckets[tool, bound] += took <= bound
            self.event("call", tool=tool, ms=round(took * 1000, 1), **seen)

    def rejected(self, status: int) -> None:
        """An HTTP request that never became a call: a bad token, a wrong Host, a malformed body."""
        with self._lock:
            self._rejected[status] += 1
        self.event("rejected", status=status)

    def event(self, kind: str, **fields: Any) -> None:
        if self.log:
            now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            self._write(json.dumps({"time": now, "event": kind, **fields}))

    def metrics(self, version: str) -> str:
        with self._lock:
            calls, buckets = dict(self._calls), dict(self._buckets)
            seconds, rejected, running = dict(self._seconds), dict(self._rejected), self._running
        out = [
            "# HELP loom_info The Loom version serving.",
            "# TYPE loom_info gauge",
            f'loom_info{{version="{version}"}} 1',
            "# HELP loom_calls_in_progress Tool calls running now.",
            "# TYPE loom_calls_in_progress gauge",
            f"loom_calls_in_progress {running}",
            "# HELP loom_calls_total Tool calls, by how they ended.",
            "# TYPE loom_calls_total counter",
        ]
        out += [f'loom_calls_total{{tool="{t}",outcome="{o}"}} {n}' for (t, o), n in sorted(calls.items())]
        out += [
            "# HELP loom_call_seconds How long tool calls took, not counting time spent queued.",
            "# TYPE loom_call_seconds histogram",
        ]
        for tool in sorted(seconds):
            count = sum(n for (t, _), n in calls.items() if t == tool)
            out += [f'loom_call_seconds_bucket{{tool="{tool}",le="{b}"}} {buckets[tool, b]}' for b in BUCKETS]
            out += [
                f'loom_call_seconds_bucket{{tool="{tool}",le="+Inf"}} {count}',
                f'loom_call_seconds_sum{{tool="{tool}"}} {seconds[tool]:.6f}',
                f'loom_call_seconds_count{{tool="{tool}"}} {count}',
            ]
        out += [
            "# HELP loom_http_rejected_total HTTP requests refused before any tool ran.",
            "# TYPE loom_http_rejected_total counter",
        ]
        out += [f'loom_http_rejected_total{{status="{s}"}} {n}' for s, n in sorted(rejected.items())]
        return "\n".join(out) + "\n"


class Readiness:
    """Whether the catalogs answer, asked at most once every `READY_TTL` seconds.

    One question at a time: while a catalog hangs, everybody else is told *not ready* at once rather
    than each leaving another thread waiting on it."""

    def __init__(self, check: Callable[[], None], telemetry: Telemetry) -> None:
        self._check = check
        self._telemetry = telemetry
        self._lock = threading.Lock()
        self._asked = float("-inf")
        self._ready = False

    def ask(self) -> bool:
        if not self._lock.acquire(blocking=False):
            return self._ready and time.monotonic() - self._asked < 2 * READY_TTL
        try:
            if time.monotonic() - self._asked >= READY_TTL:
                try:
                    self._check()
                    self._ready = True
                except Exception as e:
                    # To the operator only. Whoever is probing has not said who they are.
                    self._telemetry.event("not_ready", error=str(e))
                    self._ready = False
                self._asked = time.monotonic()
            return self._ready
        finally:
            self._lock.release()


def counted(endpoint, telemetry: Telemetry):
    """An ASGI endpoint that tells `telemetry` about every refusal it sends."""

    class Counted:
        async def __call__(self, scope, receive, send) -> None:
            async def watching(message) -> None:
                if message["type"] == "http.response.start" and message["status"] >= 400:
                    telemetry.rejected(message["status"])
                await send(message)

            await endpoint(scope, receive, watching)

    return Counted()


def operator_routes(telemetry: Telemetry, readiness: Readiness | None, metrics: bool) -> list:
    """`/healthz`, `/readyz` and, where it was asked for, `/metrics`.

    Outside the bearer check, because what calls them has no token to send, and so they say nothing
    about the data: up, ready, and counts per tool."""
    import anyio
    import anyio.to_thread
    from starlette.responses import JSONResponse, PlainTextResponse
    from starlette.routing import Route

    from ..migrate.meta import loom_version

    probes = anyio.CapacityLimiter(2)

    async def health(_request):
        return JSONResponse({"status": "ok"})

    async def ready(_request):
        answer = readiness is None
        if readiness is not None:
            with anyio.move_on_after(READY_TTL):
                answer = await anyio.to_thread.run_sync(
                    readiness.ask, limiter=probes, abandon_on_cancel=True
                )
        return JSONResponse({"status": "ready" if answer else "not ready"}, 200 if answer else 503)

    async def scrape(_request):
        return PlainTextResponse(telemetry.metrics(loom_version()), media_type="text/plain; version=0.0.4")

    routes = [Route(HEALTH_PATH, health), Route(READY_PATH, ready)]
    return [*routes, Route(METRICS_PATH, scrape)] if metrics else routes
