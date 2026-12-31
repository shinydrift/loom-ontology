"""What happened to one object before, and who or what did it, newest first.

`feed` answers a program that keeps its place. This answers whoever looks at an object and asks why
it is as it is. It reads two records, as neither is enough:

- **The table's own history** has every change, also those of loads and of programs that have never
  heard of Loom, and ends where `loom compact --expire` cut it.
- **`_loom_meta.edits`** has only actions, and has them for good.

So actions go back to the first one, and the rest goes back to `everything_since`. What a caller may
hear of a change is decided by `feed.tell` for both. No value is told: the log outlives the rows that
it is about, and must not become the way to read what somebody had erased.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .action.log import UNKNOWN_ACTOR, EditLog, render_key
from .action.result import APPLIED
from .catalog.base import ScanTooLarge, change_reader_for
from .feed import ACTION, Change, Feed, FeedError, Source, Step, grouped, tell
from .governance import PolicySet
from .model import ObjectType, coerce_value

DEFAULT_CHANGES, MAX_CHANGES = 20, 100

_LONG_ENOUGH = 5.0
"""Seconds spent on comparing versions of the table. The log answers for what is older."""


@dataclass(frozen=True)
class Past:
    changes: tuple[Change, ...]
    everything_since: datetime | None
    """Before this only actions are known. None if nothing is missing."""
    more: bool = False


@dataclass
class History:
    feed: Feed

    def of(self, object_type: str, key: Any, policies: PolicySet, limit: int = DEFAULT_CHANGES) -> Past:
        obj = self.feed.ontology.object_types.get(object_type)
        if obj is None:
            known = ", ".join(sorted(self.feed.ontology.object_types))
            raise FeedError(f"unknown objectType '{object_type}' (known: {known})")
        if not 1 <= limit <= MAX_CHANGES:
            raise FeedError(f"'limit' must be from 1 to {MAX_CHANGES}")
        (key,) = self.feed.keys(obj, [key])
        catalog = self.feed.catalogs[obj.backing_catalog]
        if not catalog.table_exists(obj.backing_table):
            return Past((), None)

        versions, is_all = change_reader_for(catalog).history(obj.backing_table)
        if is_all:
            steps, since = grouped(None, versions), None
        else:
            # What the oldest one changed cannot be told without the one before it, and neither can
            # the rest of the same change: half of an action looks like an object that was created.
            oldest = grouped(None, versions[:1])
            steps, since = grouped(versions[0].snapshot_id, versions[1:]), versions[0].at
            if steps and oldest and oldest[0].source.id and steps[0].source == oldest[0].source:
                since = steps.pop(0).at
        found: list[Change] = []
        looked_at: set[str | None] = set()
        started = time.monotonic()
        for step in reversed(steps):
            if len(found) > limit:
                break
            if step.source.key not in (None, render_key(key)):
                continue
            if time.monotonic() - started > _LONG_ENOUGH:
                since = step.at
                break
            try:
                rows = self.feed.changed(obj, step, [key])
            except ScanTooLarge:
                since = step.at
                break
            looked_at.add(step.source.id)
            told = [self.feed.event(obj, step, *pair, policies) for pair in rows]
            found += [one for one in told if one]

        if since is not None and len(found) <= limit:
            for row in EditLog(catalog).about(obj.api_name, render_key(key)):
                if row["status"] == APPLIED and row["edit_id"] not in looked_at:
                    if one := self._recorded(obj, row, policies):
                        found.append(one)
        found.sort(key=lambda one: one.at, reverse=True)
        return Past(tuple(found[:limit]), since, more=len(found) > limit)

    def _recorded(self, obj: ObjectType, row: Mapping[str, Any], policies: PolicySet) -> Change | None:
        """An action as the log has it, for a commit that the table's history has lost."""
        try:
            before, after = (self._values(obj, row[side]) for side in ("before", "after"))
        except ValueError:
            return None  # A property has another type by now, so no policy can decide about it.
        for side in (before, after):
            # The log leaves out what was masked then, and what the ontology did not have yet. A
            # policy could need it, so what it would say is not known.
            if side and policies.predicate_for(obj.api_name) and side.keys() != obj.properties.keys():
                return None
        # And what it leaves out the action cannot have changed.
        names = [n for n in obj.properties if all(side is None or n in side for side in (before, after))]
        before, after = (side and {n: side[n] for n in names} for side in (before, after))
        if obj.primary_key not in names:
            return None
        program = row["actor"] if row["actor"] != UNKNOWN_ACTOR else None
        source = Source(ACTION, row["edit_id"], row["action"], program, row["principal"], row.get("reason"))
        return tell(obj, Step(None, 0, row["recorded_at"], source), before, after, policies)

    def _values(self, obj: ObjectType, text: str | None) -> dict[str, Any] | None:
        if not text:
            return None
        return {
            name: coerce_value(obj.properties[name].type, value, self.feed.ontology.object_types)
            for name, value in json.loads(text).items()
            if name in obj.properties
        }
