"""Who changed an object, when and why: `history.History`, the stamps it reads, and its tool."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")
pytest.importorskip("duckdb", reason="needs the [duckdb] extra")

import loom.history as history_module
from loom.action import ActionError
from loom.action.log import EDIT_COLUMNS, EditLog
from loom.catalog.base import EDIT_LOG_TABLE
from loom.cli import main
from loom.compact import build_compactor
from loom.feed import FeedError
from loom.governance import Policy, PolicyError, PolicySet
from loom.history import History
from loom.mcp.server import build_server
from test_feed import NOBODY, Lake

ANN = "https://i.test#ann"


@pytest.fixture
def lake(seeded):
    return Lake(*seeded)


def past(lake, key="c2", policies=NOBODY, **kwargs):
    return History(lake.feed).of("Customer", key, policies, **kwargs)


def change(lake, tier, reason=None, customer="c2"):
    done = lake.runtime.run(
        "upgradeTier", {"customer": customer, "newTier": tier}, actor="desk", principal=ANN, reason=reason
    )
    assert done.ok, done.failures
    return done.edit_id


def said(found):
    return [(one.change, one.properties, one.source, one.by, one.reason) for one in found.changes]


def forget(lake):
    """What `loom compact --expire` leaves behind some days later."""
    compactor, soon = build_compactor(lake.ontology, lake.catalogs), datetime.now(UTC) + timedelta(days=1)
    for item in compactor.plan(soon):
        compactor.tidy(item, soon)


def test_it_says_who_did_it_through_what_and_why(lake):
    edit = change(lake, "gold", "  Asked for\nby phone ")
    one = past(lake).changes[0]
    assert one.as_json() == {
        "change": "changed",
        "properties": ["tier"],
        "source": {
            "kind": "action", "editId": edit, "action": "upgradeTier",
            "by": ANN, "program": "desk", "reason": "Asked for by phone",
        },
    }


def test_the_feed_says_the_same(lake):
    start = lake.start()
    change(lake, "gold", "Asked for by phone")
    assert lake.told(start).events[0].as_json() == past(lake).changes[0].as_json()


def test_whatever_made_the_change_newest_first(lake):
    change(lake, "gold")
    lake.outside("c2", tier="silver")
    change(lake, "gold", "Again")
    found = past(lake)
    assert said(found) == [
        ("changed", ("tier",), "action", ANN, "Again"),
        ("changed", ("tier",), "outside", None, None),
        ("changed", ("tier",), "action", ANN, None),
        ("created", (), found.changes[-1].source, None, None),
    ]
    assert found.everything_since is None and not found.more


def test_other_objects_are_not_read_and_not_told(lake, monkeypatch):
    change(lake, "gold")
    change(lake, "silver")
    compared, changed = [], lake.feed.changed
    monkeypatch.setattr(lake.feed, "changed", lambda *args: compared.append(args) or changed(*args))
    assert all(one.source != "action" for one in past(lake, "c3").changes)
    whole = len(compared)
    past(lake, "c2")
    assert len(compared) - whole == whole + 2


def test_there_can_be_more(lake):
    for tier in ("gold", "silver", "gold"):
        change(lake, tier)
    found = past(lake, limit=2)
    assert len(found.changes) == 2 and found.more


def test_actions_are_known_for_longer_than_the_table_remembers(lake):
    change(lake, "gold", "First")
    lake.outside("c2", tier="silver")
    change(lake, "gold", "Second")
    forget(lake)
    found = past(lake)
    assert said(found) == [
        ("changed", ("tier",), "action", ANN, "Second"),
        ("changed", ("tier",), "action", ANN, "First"),
    ]
    assert found.everything_since is not None
    change(lake, "silver", "Third")
    assert [one.reason for one in past(lake).changes] == ["Third", "Second", "First"]


def test_too_long_or_too_large_to_compare_leaves_the_log(lake, monkeypatch):
    change(lake, "gold", "First")
    monkeypatch.setattr(history_module, "_LONG_ENOUGH", -1)
    late = past(lake)
    monkeypatch.undo()
    lake.feed.max_bytes = 1
    for found in (late, past(lake)):
        assert [one.reason for one in found.changes] == ["First"] and found.everything_since


def test_a_refused_change_did_not_happen(lake):
    change(lake, "gold")
    forget(lake)
    refused = lake.runtime.run("upgradeTier", {"customer": "c2", "newTier": "gold"}, reason="Again")
    assert not refused.ok
    assert len(past(lake).changes) == 1


@pytest.mark.parametrize("expired", [False, True])
def test_who_may_not_see_all_of_it_is_not_told_who_and_why(lake, expired):
    edit = change(lake, "gold", "Pays a lot")
    if expired:
        forget(lake)
    only_gold = lake.governed("- name: gold-only", "  objectType: Customer", "  rows: \"object.tier == 'gold'\"")
    one = past(lake, policies=only_gold).changes[0]
    assert one.as_json() == {
        "change": "created", "properties": [], "source": {"kind": "action", "editId": edit},
    }


@pytest.mark.parametrize("expired", [False, True])
def test_nothing_is_told_of_what_a_caller_may_not_see(lake, expired):
    change(lake, "gold", "Pays a lot")
    if expired:
        forget(lake)
    nobody = lake.governed("- name: closed-only", "  objectType: Customer", "  rows: \"object.tier == 'closed'\"")
    assert past(lake, policies=nobody).changes == ()


def test_a_masked_change_is_not_told_and_its_reason_neither(lake):
    change(lake, "gold", "Pays a lot")
    lake.outside("c2", tier="silver", full_name="Someone Else")
    policies = (Policy("no-tier", "Customer", mask=("tier",)),)
    masked = PolicySet(policies=policies, masks={"Customer": {"tier": "no-tier"}})
    found = past(lake, policies=masked).changes
    assert [one.properties for one in found if one.change == "changed"] == [("name",)]
    assert not any(one.reason for one in found)


def test_what_cannot_be_asked(lake):
    with pytest.raises(FeedError, match="unknown objectType"):
        History(lake.feed).of("Nothing", "c1", NOBODY)
    with pytest.raises(FeedError, match="limit"):
        past(lake, limit=0)
    assert past(lake, "nobody").changes == ()


def test_a_reason_is_a_sentence_and_not_a_text(lake):
    with pytest.raises(ActionError, match="at most 300"):
        change(lake, "gold", "x" * 301)
    assert all(one.source != "action" for one in past(lake).changes)


def test_a_log_from_before_there_were_reasons_gets_the_column(lake):
    catalog = lake.catalogs["local"]
    older = tuple(c for c in EDIT_COLUMNS if c.name != "reason")
    if not catalog.table_exists(EDIT_LOG_TABLE):
        catalog.ensure_namespace(EDIT_LOG_TABLE)
        catalog.create_table(EDIT_LOG_TABLE, older, properties={})
    assert "reason" not in catalog.describe(EDIT_LOG_TABLE).columns
    change(lake, "gold", "Asked for by phone")
    assert [row["reason"] for row in EditLog(catalog).history()] == ["Asked for by phone"]


def test_the_command_takes_a_reason(lake):
    ontology = str(lake.target / "ontology")
    args = ["--param", "customer=c2", "--param", "newTier=gold", "--reason", "Tidying up", "--yes"]
    assert main(["run", "upgradeTier", ontology, *args]) == 0
    assert past(lake).changes[0].reason == "Tidying up"


# ---- the tool ------------------------------------------------------------------------


def served(lake, **mcp):
    config = replace(lake.config, mcp=replace(lake.config.mcp, embedding=None, writes=True, **mcp))
    return build_server(lake.ontology, config, lake.catalogs)[0]


def test_nothing_is_added_unless_the_deployment_asks(lake):
    plain, asked = served(lake), served(lake, history=True)
    assert asked.tools.keys() - plain.tools.keys() == {"list_object_changes"}
    assert "reason" in asked.tools["run_upgrade_tier"].input_schema["properties"]
    assert "reason" not in plain.tools["run_upgrade_tier"].input_schema["properties"]


def test_an_agent_gives_a_reason_and_another_reads_it(lake):
    server = served(lake, history=True, actor="desk")
    values = {"parameters": {"customer": "c2", "newTier": "gold"}, "reason": "Asked for by phone"}
    done, _ = server.call("run_upgrade_tier", values)
    text, is_error = server.call("list_object_changes", {"objectType": "Customer", "key": "c2", "limit": 1})
    found = json.loads(text)
    assert not is_error and found["more"] and found["everythingSince"] is None
    (one,) = found["changes"]
    assert datetime.fromisoformat(one["at"]).tzinfo
    assert one["source"] == {
        "kind": "action", "editId": json.loads(done)["editId"], "action": "upgradeTier",
        "program": "desk", "reason": "Asked for by phone",
    }
    text, is_error = server.call("list_object_changes", {"objectType": "Nothing", "key": "c2"})
    assert is_error and "unknown objectType" in text


def test_a_type_with_the_name_of_the_tool_is_refused(lake):
    types = lake.ontology.object_types
    types["ObjectChanges"] = replace(types["Customer"], api_name="ObjectChanges")
    with pytest.raises(PolicyError, match="list_object_changes"):
        served(lake, history=True)
