"""`loom embed --watch`: the same reconcile, over and over, for as long as it is left running.

It looks before it reads. Nothing can have fallen behind while every table it reads from is at the
snapshot the last good pass saw, so a pass over documents nobody changed costs a metadata request
per table and calls no model.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

from ..action.result import REFUSED
from ..catalog.base import CatalogError
from .runtime import MODEL_CHANGED, EmbedResult, EmbedRuntime


def watch(
    runtime: EmbedRuntime,
    object_type: str | None,
    seconds: float,
    *,
    sleep: Callable[[float], Any] = time.sleep,
) -> Iterator[EmbedResult]:
    """Reconcile now and every `seconds` after, yielding each result that had anything to say.

    A failure does not end it: an unreachable model or catalog, or a second reconcile running, is
    tried again next time. A changed model does, because only a person can decide to pay for that."""
    seen: Any = None
    while True:
        try:
            # Read before the pass, so a change that lands during it is caught by the next one.
            at = runtime.snapshots(object_type)
        except CatalogError:
            at = None  # let the reconcile say what is wrong
        if at is None or at != seen:
            result = runtime.reconcile(object_type)
            seen = at if result.ok else None
            if not result.ok or result.changed:
                yield result
            if result.status == REFUSED and any(f.code == MODEL_CHANGED for f in result.failures):
                return
        sleep(seconds)
