"""`Feed`: what changed since a cursor, read out of real Iceberg tables."""

from __future__ import annotations

import math
import random
import threading
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")

import pyarrow as pa
from pyiceberg.expressions import EqualTo

import loom.feed as feed_module
from loom.action import ActionRuntime
from loom.catalog import CatalogError, open_catalogs
from loom.cli import main
from loom.compact import build_compactor
from loom.config import find_config, load_config
from loom.errors import Diagnostics
from loom.feed import Feed, FeedError
from loom.governance import PolicySet, bind_policies

CUSTOMERS = "crm.customers"
NOBODY = PolicySet()


class Lake:
    def __init__(self, target, ontology, config):
        self.target, self.ontology, self.config = target, ontology, config
        self.catalogs = open_catalogs(config)
        self.runtime = ActionRuntime(ontology=ontology, catalogs=self.catalogs)
        self.feed = Feed(ontology, self.catalogs)

    def table(self, name=CUSTOMERS):
        return self.catalogs["local"]._load(name)

    def upgrade(self, customer, tier):
        done = self.runtime.run("upgradeTier", {"customer": customer, "newTier": tier})
        assert done.ok, done.failures
        return done.edit_id

    def outside(self, key, **values):
        """What a program that has never heard of Loom does: an overwrite, or a delete."""
        table = self.table()
        rows = table.scan(row_filter=EqualTo("id", key)).to_arrow()
        if not values:
            table.delete(EqualTo("id", key))
            return
        row = {**(rows.to_pylist() or [{"id": key}])[0], **values}
        table.overwrite(pa.Table.from_pylist([row], schema=rows.schema), overwrite_filter=EqualTo("id", key))

    def start(self, object_type="Customer"):
        return self.feed.since(object_type, None, NOBODY).cursor

    def told(self, cursor, policies=NOBODY, **kwargs):
        return self.feed.since("Customer", cursor, policies, **kwargs)

    def governed(self, *lines):
        path = self.target / "loom.yaml"
        path.write_text(
            path.read_text().replace("governance:\n", "governance:\n  policies:\n" + "".join(f"    {x}\n" for x in lines))
        )
        diag = Diagnostics()
        config = load_config(find_config(self.target / "ontology"), diag)
        diag.raise_if_errors()
        return bind_policies(self.ontology, config.policies, {}).select(None)


@pytest.fixture
def lake(seeded):
    return Lake(*seeded)


def said(changes):
    return [(e.key, e.change, e.properties, e.source) for e in changes.events]


def test_it_starts_from_now(lake):
    first = lake.feed.since("Customer", None, NOBODY)
    assert first.events == () and not first.truncated and not first.more
    again = lake.told(first.cursor)
    assert again == first


def test_an_action_is_told_once_with_the_id_its_caller_was_given(lake):
    start = lake.start()
    edit = lake.upgrade("c2", "gold")
    found = lake.told(start)
    assert said(found) == [("c2", "changed", ("tier",), "action")]
    assert found.events[0].source_id == edit
    assert abs(found.events[0].at - datetime.now(UTC)) < timedelta(minutes=1)
    assert lake.told(found.cursor).events == ()
    assert lake.told(start).events == found.events  # the same ids, so a repeat can be recognised


def test_actions_on_one_object_are_told_one_by_one(lake):
    start = lake.start()
    edits = [lake.upgrade("c2", tier) for tier in ("gold", "silver", "gold")]
    assert [e.source_id for e in lake.told(start).events] == edits


def test_changes_from_outside_are_told_though_nobody_logged_them(lake):
    start = lake.start()
    lake.outside("c2", tier="gold")
    lake.outside("c9", full_name="Edsger Dijkstra", tier="gold")
    lake.outside("c3")
    assert said(lake.told(start)) == [
        ("c2", "changed", ("tier",), "outside"),
        ("c3", "removed", (), "outside"),
        ("c9", "created", (), "outside"),
    ]


def test_a_column_the_ontology_does_not_know_is_nobodys_news(lake):
    start = lake.start()
    lake.outside("c2", region="apac")
    found = lake.told(start)
    assert found.events == () and found.cursor != start


def test_tidying_is_not_a_change(lake):
    for tier in ("gold", "silver", "gold", "silver", "gold", "silver"):
        lake.runtime.run("recordOrder", {"orderId": f"n-{tier}-{random.random()}", "customer": "c1", "total": "1.00"})
    start = lake.feed.since("Order", None, NOBODY)
    assert main(["compact", str(lake.target / "ontology"), "--yes"]) == 0
    after = lake.feed.since("Order", start.cursor, NOBODY)
    assert after.cursor != start.cursor and after.events == () and not after.truncated
    # And it does not get in the way of what comes after it.
    lake.runtime.run("recordOrder", {"orderId": "new", "customer": "c1", "total": "1.00"})
    assert [e.key for e in lake.feed.since("Order", start.cursor, NOBODY).events] == ["new"]


def test_a_load_that_replaces_a_table_tells_only_what_is_different(lake):
    start = lake.start()
    table = lake.table()
    rows = table.scan().to_arrow()
    writer = lake.catalogs["local"]
    changed = [{**r, "tier": "gold"} if r["id"] == "c2" else r for r in rows.to_pylist()]
    writer.replace_table(
        CUSTOMERS, changed,
        expect_snapshot_id=table.current_snapshot().snapshot_id, commit_properties={"loom.load_id": "load-1"},
    )
    found = lake.told(start)
    assert said(found) == [("c2", "changed", ("tier",), "load")]
    assert found.events[0].source_id == "load-1"


def test_only_the_objects_asked_for(lake):
    start = lake.start()
    lake.upgrade("c2", "gold")
    lake.outside("c3", tier="gold")
    assert [e.key for e in lake.told(start, keys=["c3", "c4"]).events] == ["c3"]
    assert lake.told(start, keys=["c4"]).events == ()


def test_pages_lose_and_repeat_nothing_while_more_keeps_arriving(lake):
    start = lake.start()
    for i in range(7):
        lake.outside(f"n{i}", full_name="N", tier="gold")
    whole = lake.told(start)
    seen, cursor, more = [], start, True
    while more:
        page = lake.told(cursor, limit=2)
        assert len(page.events) <= 2
        seen += [e.key for e in page.events]
        if len(seen) == 4:
            lake.outside("late", full_name="L", tier="gold")  # joins the commits being told
        cursor, more = page.cursor, page.more
    assert seen == [e.key for e in whole.events] + ["late"]


def test_far_behind_it_says_what_is_different_and_not_every_step(lake, monkeypatch):
    monkeypatch.setattr(feed_module, "_MOST_STEPS", 3)
    start = lake.start()
    for tier in ("gold", "silver", "gold", "silver", "gold"):
        lake.upgrade("c2", tier)
    lake.outside("c3", tier="gold")
    assert said(lake.told(start)) == [
        ("c2", "changed", ("tier",), "several"),
        ("c3", "changed", ("tier",), "several"),
    ]


def test_a_long_answer_goes_out_in_parts(lake, monkeypatch):
    monkeypatch.setattr(feed_module, "_LONG_ENOUGH", -1)
    start = lake.start()
    lake.upgrade("c2", "gold")
    lake.upgrade("c2", "silver")
    first = lake.told(start)
    second = lake.told(first.cursor)
    assert (len(first.events), first.more, len(second.events), second.more) == (1, True, 1, False)


def test_a_cursor_from_before_the_history_is_said_to_be(lake):
    start = lake.start()
    lake.upgrade("c2", "gold")
    middle = lake.told(start).cursor
    lake.upgrade("c2", "silver")
    compactor = build_compactor(lake.ontology, lake.catalogs)
    soon = datetime.now(UTC) + timedelta(days=1)
    for item in compactor.plan(soon):
        compactor.tidy(item, soon)
    for cursor in (start, middle):
        lost = lake.told(cursor)
        assert lost.truncated and lost.events == ()
        lake.upgrade("c2", "gold" if cursor == start else "silver")
        assert len(lake.told(lost.cursor).events) == 1


def test_a_table_made_anew_is_a_gap_and_not_silence(lake):
    start = lake.start()
    impl = lake.catalogs["local"]._impl
    schema = lake.table().schema()
    impl.drop_table(CUSTOMERS)
    impl.create_table(CUSTOMERS, schema)
    lost = lake.told(start)
    assert lost.truncated
    lake.outside("c1", full_name="Ada", tier="gold")
    assert said(lake.told(lost.cursor)) == [("c1", "created", (), "outside")]


def test_an_empty_table_and_then_its_first_rows(project):
    target, ontology, config = project
    assert main(["apply", str(target / "ontology"), "--yes"]) == 0
    lake = Lake(target, ontology, config)
    start = lake.start()
    lake.outside("c1", full_name="Ada", tier="gold")
    assert said(lake.told(start)) == [("c1", "created", (), "outside")]


def test_a_table_that_is_not_there_yet(project):
    lake = Lake(*project)
    start = lake.start()
    assert lake.told(start).events == ()
    assert main(["apply", str(lake.target / "ontology"), "--yes"]) == 0
    lake.outside("c1", full_name="Ada", tier="gold")
    assert [e.key for e in lake.told(start).events] == ["c1"]


def test_changes_older_than_asked_for_are_left_out_and_said_to_be(lake):
    start = lake.start()
    lake.upgrade("c2", "gold")
    none = lake.told(start, max_age=timedelta(0))
    assert none.truncated and none.events == () and lake.told(none.cursor).events == ()
    all_of_it = lake.told(start, max_age=timedelta(hours=1))
    assert not all_of_it.truncated and len(all_of_it.events) == 1


@pytest.mark.parametrize("is_free", [True, False])
def test_a_large_comparison_takes_a_place_or_waits_for_one(lake, monkeypatch, is_free):
    monkeypatch.setattr("loom.room.SMALL_SCAN", 1)
    start = lake.start()
    lake.upgrade("c2", "gold")
    lake.feed.max_bytes, lake.feed.large = 10**9, threading.BoundedSemaphore(1)
    if not is_free:
        lake.feed.large.acquire()
        threading.Timer(0.3, lake.feed.large.release).start()
    assert said(lake.told(start)) == [("c2", "changed", ("tier",), "action")]
    assert lake.feed.large.acquire(blocking=False)


def test_too_much_to_compare_is_skipped_and_said_to_be(lake):
    start = lake.start()
    lake.upgrade("c2", "gold")
    lake.feed.max_bytes = 1
    skipped = lake.told(start)
    assert skipped.truncated and skipped.events == ()
    lake.feed.max_bytes = 10**9
    lake.upgrade("c2", "silver")
    assert said(lake.told(skipped.cursor)) == [("c2", "changed", ("tier",), "action")]


def test_a_renamed_or_added_column_is_no_change(lake):
    start = lake.start()
    with lake.table().update_schema() as update:
        update.rename_column("region", "area")
    lake.upgrade("c2", "gold")
    assert said(lake.told(start)) == [("c2", "changed", ("tier",), "action")]


# ---- what a policy withholds -------------------------------------------------------


def test_a_row_out_of_sight_makes_no_event_and_crossing_the_line_does(lake):
    gold_only = lake.governed("- { name: gold, objectType: Customer, rows: \"object.tier == 'gold'\" }")
    start = lake.start()
    lake.outside("c3", tier="silver")  # bronze to silver: never in sight
    lake.outside("c2", tier="gold")
    lake.outside("c1", tier="silver")
    assert said(lake.told(start, gold_only)) == [
        ("c1", "removed", (), "outside"),
        ("c2", "created", (), "outside"),
    ]
    assert len(lake.told(start).events) == 3


def test_a_masked_property_makes_no_event_and_is_not_named(lake):
    masked = lake.governed("- { name: no-value, objectType: Customer, mask: [ltv] }")
    start = lake.start()
    lake.outside("c1", lifetime_value=1.0)
    lake.outside("c2", lifetime_value=2.0, tier="gold")
    assert said(lake.told(start, masked)) == [("c2", "changed", ("tier",), "outside")]
    assert said(lake.told(start))[0] == ("c1", "changed", ("ltv",), "outside")


# ---- what it refuses ---------------------------------------------------------------


def test_what_cannot_be_asked(lake):
    start = lake.start()
    with pytest.raises(FeedError, match="unknown objectType 'Nope'"):
        lake.feed.since("Nope", None, NOBODY)
    with pytest.raises(FeedError, match="is for 'Customer'"):
        lake.feed.since("Order", start, NOBODY)
    for bad in ("nonsense", "", "é", "W10", "MQ"):
        with pytest.raises(FeedError, match="not one this server gave"):
            lake.told(bad)
    for keys in ([], ["x"] * 201):
        with pytest.raises(FeedError, match="1 to 200"):
            lake.told(start, keys=keys)
    with pytest.raises(FeedError, match="Customer key"):
        lake.told(start, keys=[{"a": 1}])


def test_a_catalog_without_history_is_refused_at_the_start(lake):
    class ReadOnly:
        name = "plain"

    with pytest.raises(CatalogError, match="ChangeReader"):
        Feed(lake.ontology, {"local": ReadOnly()})


# ---- the comparison itself ---------------------------------------------------------


def test_it_finds_what_comparing_every_row_finds():
    from loom.catalog.pyiceberg_catalog import _differing

    rng = random.Random(7)
    schema = pa.schema([("k", pa.string()), ("n", pa.float64()), ("t", pa.string())])
    values = [None, math.nan, 0.0, 1.5]

    def plain(row):
        return row and tuple("nan" if isinstance(v, float) and math.isnan(v) else v for v in row.values())

    for _ in range(200):
        sides = [
            {k: {"k": k, "n": rng.choice(values), "t": rng.choice([None, "", "a"])} for k in "abcdef" if rng.random() < 0.7}
            for _ in range(2)
        ]
        old, new = (pa.Table.from_pylist(rng.sample(list(s.values()), len(s)), schema=schema) for s in sides)
        found = [(plain(a), plain(b)) for a, b in _differing(old, new, "k")]
        both = [(plain(sides[0].get(k)), plain(sides[1].get(k))) for k in "abcdef"]
        assert found == [(a, b) for a, b in both if a != b]
