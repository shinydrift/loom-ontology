"""What changed in the objects of an ontology since somebody last asked.

Every commit to an Iceberg table leaves a snapshot behind, whoever made it: an action, a load, or a
program that has never heard of Loom. So the feed is not kept anywhere. It is worked out from a
table's own history, by comparing the snapshot a subscriber last heard of with the ones after it.
`_loom_meta.edits` would be the obvious source and is the wrong one: it knows only of actions, holds
refusals beside them, and is written after the change it describes, so an entry can be missing.

- **The subscriber keeps its place.** A cursor names a snapshot, and Loom remembers nobody.
- **An event names an object and never says what is in it.** Whoever wants to know reads the object,
  under the policies of that moment. What a policy withholds from a caller makes no event: a row
  they may not see, and a masked property.
- **Leaving a caller's sight looks like being removed**, and entering it like being created, for the
  reason `Resolver.get` answers a withheld row with None.
- **History ends where `loom compact --expire` cut it.** A cursor from before that is answered with
  `truncated`, which tells the subscriber to look at its objects again.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .action.log import UNKNOWN_ACTOR
from .catalog.base import Catalog, ScanTooLarge, Version, change_reader_for
from .governance import PolicySet
from .model import ObjectType, Ontology, coerce_value
from .predicate import admits
from .room import read_within

CREATED, CHANGED, REMOVED = "created", "changed", "removed"
ACTION, LOAD, OUTSIDE, SEVERAL = "action", "load", "outside", "several"

MAX_KEYS = 200
DEFAULT_EVENTS, MAX_EVENTS = 100, 1000

_MOST_STEPS = 20
"""Commits looked at one by one. Further behind than that, they are compared all at once, which costs
as much as one and says what is different but not which commit did it."""

_LONG_ENOUGH = 2.0
"""Seconds after which an answer goes out with what it has, and `more`."""


class FeedError(ValueError):
    """A question the feed cannot take: an unknown object type, a bad key, a cursor it never gave."""


@dataclass(frozen=True)
class Change:
    id: str
    at: datetime
    object_type: str
    key: Any
    change: str
    properties: tuple[str, ...]
    source: str
    source_id: str | None = None
    name: str | None = None
    """The action or the ingest entry."""
    program: str | None = None
    """The deployment or command that it ran through, as the logs' `actor`."""
    by: str | None = None
    """The attested caller of an action, as the edit log's `principal`."""
    reason: str | None = None

    def as_json(self) -> dict[str, Any]:
        """What `events/poll` and `list_object_changes` say alike."""
        is_action = self.source == ACTION
        source = {
            "kind": self.source,
            "editId" if is_action else "loadId": self.source_id,
            "action" if is_action else "load": self.name,
            "by": self.by,
            "program": self.program,
            "reason": self.reason,
        }
        return {
            "change": self.change,
            "properties": list(self.properties),
            "source": {name: value for name, value in source.items() if value is not None},
        }


@dataclass(frozen=True)
class Changes:
    events: tuple[Change, ...]
    cursor: str
    truncated: bool = False
    more: bool = False


@dataclass(frozen=True)
class Source:
    """What made a commit, as far as the commit itself says. The edit log holds the same."""

    kind: str
    id: str | None = None
    name: str | None = None
    program: str | None = None
    by: str | None = None
    reason: str | None = None
    key: str | None = None
    """The one object that an action changed, as the edit log writes a key."""


@dataclass(frozen=True)
class Step:
    """Neighbouring snapshots told as one: those of one edit or load, or a run of outside commits.

    An action that changes a row makes two snapshots, a delete and an append, and so does another
    program's overwrite. Told apart they would say the object was removed and created."""

    before: int | None
    after: int
    at: datetime
    source: Source


@dataclass(frozen=True)
class _Place:
    """Where a subscriber is: after snapshot `at`, or `told` rows into the step from there to `to`."""

    at: int | None
    to: int | None = None
    told: int = 0

    def cursor(self, object_type: str) -> str:
        raw = json.dumps([1, object_type, self.at, self.to, self.told], separators=(",", ":"))
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


@dataclass
class Feed:
    ontology: Ontology
    catalogs: Mapping[str, Catalog]
    max_bytes: int | None = None
    large: Any = None
    """The places for large reads, shared with the engine. See `room.read_within`."""

    def __post_init__(self) -> None:
        for name in sorted({o.backing_catalog for o in self.ontology.object_types.values()}):
            change_reader_for(self.catalogs[name])

    def since(
        self,
        object_type: str,
        cursor: str | None,
        policies: PolicySet,
        *,
        keys: Sequence[Any] | None = None,
        limit: int = DEFAULT_EVENTS,
        max_age: timedelta | None = None,
    ) -> Changes:
        """The changes after `cursor`, oldest first, for a caller these policies were decided for.

        Without a cursor it answers with the place to start from, which is now."""
        obj = self.ontology.object_types.get(object_type)
        if obj is None:
            known = ", ".join(sorted(self.ontology.object_types))
            raise FeedError(f"unknown objectType '{object_type}' (known: {known})")
        wanted = self.keys(obj, keys)
        place = None if cursor is None else _read(cursor, object_type)
        catalog = self.catalogs[obj.backing_catalog]
        reader = change_reader_for(catalog)
        table = obj.backing_table

        exists = catalog.table_exists(table)
        now = catalog.current_snapshot_id(table) if exists else None
        if place is None:
            return Changes((), _Place(now).cursor(object_type))
        if now == place.at:
            return Changes((), _Place(now).cursor(object_type))
        versions = reader.versions(table, place.at) if exists else None
        if versions is None:
            return Changes((), _Place(now).cursor(object_type), truncated=True)

        truncated = False
        if max_age is not None:
            oldest = datetime.now(UTC) - max_age
            fresh = [i for i, v in enumerate(versions) if v.at >= oldest]
            first = fresh[0] if fresh else len(versions)
            if first:
                truncated = True
                place = _Place(versions[first - 1].snapshot_id)
                versions = versions[first:]

        events: list[Change] = []
        started = time.monotonic()
        for i, step in enumerate(_steps(place, versions)):
            if len(events) >= limit or (i and time.monotonic() - started > _LONG_ENOUGH):
                return Changes(tuple(events), place.cursor(object_type), truncated, more=True)
            try:
                rows = self.changed(obj, step, wanted)
            except ScanTooLarge:
                # Asking again would end the same way, so the subscriber is moved past it and told.
                truncated, place = True, _Place(step.after)
                continue
            told = place.told if step.after == place.to else 0
            for pair in rows[told:]:
                if len(events) >= limit:
                    place = _Place(step.before, step.after, told)
                    return Changes(tuple(events), place.cursor(object_type), truncated, more=True)
                told += 1
                event = self.event(obj, step, *pair, policies)
                if event is not None:
                    events.append(event)
            place = _Place(step.after)
        # Past the tidying at the end as well, or a quiet table would leave its subscribers behind until
        # their place in its history expired. And not to `now`: what landed meanwhile is told next time.
        end = _Place(versions[-1].snapshot_id) if versions else place
        return Changes(tuple(events), end.cursor(object_type), truncated)

    def keys(self, obj: ObjectType, keys: Sequence[Any] | None) -> list[Any] | None:
        if keys is None:
            return None
        if not 1 <= len(keys) <= MAX_KEYS:
            raise FeedError(f"'keys' takes 1 to {MAX_KEYS} keys, or is left out for every object")
        try:
            return [
                coerce_value(obj.pk_property.type, k, self.ontology.object_types, f"{obj.api_name} key")
                for k in keys
            ]
        except ValueError as e:
            raise FeedError(str(e)) from e

    def changed(
        self, obj: ObjectType, step: Step, keys: Sequence[Any] | None
    ) -> list[tuple[dict | None, dict | None]]:
        reader = change_reader_for(self.catalogs[obj.backing_catalog])
        return read_within(
            lambda room: reader.changed_rows(
                obj.backing_table, obj.pk_property.column, [p.column for p in obj.properties.values()],
                before=step.before, after=step.after, keys=keys, **room.limits(),
            ),
            self.max_bytes,
            self.large,
        )

    def event(
        self, obj: ObjectType, step: Step, before: dict | None, after: dict | None, policies: PolicySet
    ) -> Change | None:
        rows = [
            None if row is None else {name: row.get(p.column) for name, p in obj.properties.items()}
            for row in (before, after)
        ]
        return tell(obj, step, *rows, policies)


def tell(
    obj: ObjectType, step: Step, before: dict | None, after: dict | None, policies: PolicySet
) -> Change | None:
    """What a caller hears of one object that differs, given by property name, or None.

    Who made the change and why is told only to a caller who sees all of it. A row that left their
    sight must look removed, which "assigned to another team by Ann" would give away, and the
    reason for a change to a masked property could name its value."""
    rule = policies.predicate_for(obj.api_name)
    was, now = (row if row is None or rule is None or admits(rule, row) else None for row in (before, after))
    masked = policies.masked(obj.api_name)
    properties: tuple[str, ...] = ()
    if was is None and now is None:
        return None
    if was is None or now is None:
        change = CREATED if was is None else REMOVED
    else:
        change = CHANGED
        properties = tuple(n for n in now if n not in masked and not _same(was[n], now[n]))
        if not properties:
            return None
    key = (now or was)[obj.primary_key]
    whole = was is before and now is after
    if change == CHANGED:
        whole = whole and all(_same(before.get(n), after.get(n)) for n in masked)
    source = step.source if whole else Source(step.source.kind, step.source.id)
    told = json.dumps([obj.api_name, str(key), step.after])
    return Change(
        id=hashlib.sha256(told.encode()).hexdigest()[:32],
        at=step.at, object_type=obj.api_name, key=key, change=change, properties=properties,
        source=source.kind, source_id=source.id, name=source.name, program=source.program,
        by=source.by, reason=source.reason,
    )


def _same(a: Any, b: Any) -> bool:
    return a == b or (a != a and b != b)


def _source(version: Version) -> Source | None:
    """Who made a snapshot, or None for `loom compact`, which changes no row."""
    stamps = version.stamps
    if "loom.compact_id" in stamps:
        return None
    program = stamps.get("loom.actor")
    if program == UNKNOWN_ACTOR:
        program = None
    if edit := stamps.get("loom.edit_id"):
        return Source(
            ACTION, edit, stamps.get("loom.action"), program,
            stamps.get("loom.principal"), stamps.get("loom.reason"), stamps.get("loom.key"),
        )
    if load := stamps.get("loom.load_id"):
        return Source(LOAD, load, stamps.get("loom.ingest"), program)
    return Source(OUTSIDE)


def _steps(place: _Place, versions: Sequence[Version]) -> list[Step]:
    done, rest = [], list(versions)
    if place.to is not None:
        # Finished as it was begun: more outside commits may have joined it since.
        cut = next((i for i, v in enumerate(rest) if v.snapshot_id == place.to), None)
        if cut is not None:
            begun, rest = rest[: cut + 1], rest[cut + 1 :]
            done = [_together(place.at, begun)]
    steps = grouped(done[-1].after if done else place.at, rest)
    if len(steps) > _MOST_STEPS:
        steps = [_together(steps[0].before, rest)]
    return done + steps


def grouped(before: int | None, versions: Sequence[Version]) -> list[Step]:
    """The changes that these snapshots make, oldest first. `before` is the one they follow."""
    out: list[Step] = []
    for v in versions:
        source = _source(v)
        if source is None:
            before = v.snapshot_id
            continue
        last = out[-1] if out else None
        if last and last.after == before and last.source == source:
            out[-1] = Step(last.before, v.snapshot_id, v.at, source)
        else:
            out.append(Step(before, v.snapshot_id, v.at, source))
        before = v.snapshot_id
    return out


def _together(before: int | None, versions: Sequence[Version]) -> Step:
    sources = {s for s in map(_source, versions) if s is not None}
    source = sources.pop() if len(sources) == 1 else Source(SEVERAL)
    return Step(before, versions[-1].snapshot_id, versions[-1].at, source)


def _read(cursor: str, object_type: str) -> _Place:
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        version, about, at, to, told = raw
        ok = version == 1 and isinstance(told, int) and told >= 0
        ok = ok and all(s is None or type(s) is int for s in (at, to))
    except (ValueError, TypeError, binascii.Error):
        ok = False
    if not ok:
        raise FeedError("'cursor' is not one this server gave. Leave it out to start from now")
    if about != object_type:
        raise FeedError(f"'cursor' is for '{about}', not for '{object_type}'")
    return _Place(at, to, told)

