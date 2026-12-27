"""What a write reports when the catalog's answer cannot be taken at its word.

The faults go in at `commit_table`, the call that asks the catalog to swap a table's metadata, so
everything either side of it is the real thing: real Iceberg commits, read back from the table."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")

from pyiceberg.exceptions import BadRequestError, CommitFailedException, CommitStateUnknownException

from loom.action import ActionRuntime
from loom.catalog import open_catalogs, pyiceberg_catalog
from loom.catalog.base import ConcurrencyError, UnknownOutcomeError

CUSTOMERS, ORDERS = "crm.customers", "sales.orders"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(pyiceberg_catalog, "_SETTLE_WAITS", (0.0, 0.0, 0.0))


@pytest.fixture
def lake(seeded):
    _, ontology, config = seeded
    catalogs = open_catalogs(config)
    return ActionRuntime(ontology=ontology, catalogs=catalogs), catalogs["local"], config


def on_commit(monkeypatch, catalog, table, fault, times=1):
    """Run `fault(commit)` in place of the next `times` commits to `table`."""
    real, left = catalog._impl.commit_table, [times]

    def commit_table(tbl, requirements, updates):
        def commit():
            return real(tbl, requirements, updates)

        if ".".join(tbl.name()) != table or not left[0]:
            return commit()
        left[0] -= 1
        return fault(commit)

    monkeypatch.setattr(catalog._impl, "commit_table", commit_table)


def lands_then(error):
    def fault(commit):
        commit()
        raise error

    return fault


def never_lands(error):
    def fault(_commit):
        raise error

    return fault


def rows(config, table):
    return {r["id"]: r for r in open_catalogs(config)["local"].scan(table).to_pylist()}


def edits(config):
    return open_catalogs(config)["local"].scan("_loom_meta.edits").to_pylist()


UPGRADE = ("upgradeTier", {"customer": "c3", "newTier": "gold"})


@pytest.mark.parametrize(
    "error",
    [CommitStateUnknownException("gateway timeout"), ConnectionError("reset"), CommitFailedException("sent twice")],
    ids=["timeout", "dropped", "refused-on-resend"],
)
def test_a_write_that_landed_is_applied_whatever_the_catalog_answered(lake, monkeypatch, error):
    runtime, catalog, config = lake
    on_commit(monkeypatch, catalog, CUSTOMERS, lands_then(error))

    result = runtime.run(*UPGRADE)

    assert (result.status, result.attempts, result.failures) == ("applied", 1, ())
    assert rows(config, CUSTOMERS)["c3"]["tier"] == "gold"
    assert [e["status"] for e in edits(config)] == ["applied"]


def test_a_write_nobody_can_account_for_says_so_and_is_not_retryable(lake, monkeypatch):
    runtime, catalog, config = lake
    on_commit(monkeypatch, catalog, CUSTOMERS, never_lands(CommitStateUnknownException("gateway timeout")))

    result = runtime.run(*UPGRADE)

    assert result.status == "failed"
    [failure] = result.failures
    assert failure.code == "write_unknown" and not failure.retryable
    assert failure.detail["editId"] == result.edit_id
    assert "may or may not" in failure.message and "Read Customer 'c3'" in failure.message
    [edit] = edits(config)
    assert json.loads(edit["failures"])[0]["code"] == "write_unknown"


def test_a_write_the_catalog_turned_down_is_still_a_plain_failure(lake, monkeypatch):
    runtime, catalog, config = lake
    on_commit(monkeypatch, catalog, CUSTOMERS, never_lands(BadRequestError("no")))

    result = runtime.run(*UPGRADE)

    assert [f.code for f in result.failures] == ["write_failed"]
    assert rows(config, CUSTOMERS)["c3"]["tier"] == "bronze"


def test_an_unanswered_write_that_can_no_longer_land_is_tried_again(lake, monkeypatch):
    """Somebody else committed, so the lost commit's assertion is stale: it is safe to go again."""
    runtime, catalog, config = lake

    def fault(_commit):
        other = open_catalogs(config)["local"]
        row = rows(config, CUSTOMERS)["c1"]
        other.replace_row(
            CUSTOMERS, "id", "c1", {**row, "region": "amer"},
            expect_snapshot_id=other.current_snapshot_id(CUSTOMERS), commit_properties={},
        )
        raise CommitStateUnknownException("gateway timeout")

    on_commit(monkeypatch, catalog, CUSTOMERS, fault)
    result = runtime.run(*UPGRADE)

    assert (result.status, result.attempts) == ("applied", 2)
    after = rows(config, CUSTOMERS)
    assert (after["c1"]["region"], after["c3"]["tier"]) == ("amer", "gold")


def test_a_rival_that_commits_at_the_last_moment_cannot_be_written_over(lake, monkeypatch):
    """pyiceberg 0.12 retries a refused commit against whatever the table is at by then, dropping the
    snapshot this write asserted. Two creates of one key would both land, so that step is refused."""
    runtime, catalog, config = lake
    order = {"orderId": "o9", "customer": "c1", "total": "1.00"}

    def fault(commit):
        rival = ActionRuntime(ontology=runtime.ontology, catalogs=open_catalogs(config))
        assert rival.run("recordOrder", order).status == "applied"
        return commit()

    on_commit(monkeypatch, catalog, ORDERS, fault)
    result = runtime.run("recordOrder", {**order, "total": "2.00"})

    assert [f.code for f in result.failures] == ["object_exists"]
    written = open_catalogs(config)["local"].scan(ORDERS).to_pylist()
    assert [str(r["total_amount"]) for r in written if r["id"] == "o9"] == ["1.00"]


def test_the_stale_snapshot_is_reported_as_a_conflict_at_the_port(lake, monkeypatch):
    _, catalog, config = lake
    row = rows(config, CUSTOMERS)["c2"]

    def fault(commit):
        other = open_catalogs(config)["local"]
        other.replace_row(
            CUSTOMERS, "id", "c2", {**row, "region": "theirs"},
            expect_snapshot_id=other.current_snapshot_id(CUSTOMERS), commit_properties={},
        )
        return commit()

    on_commit(monkeypatch, catalog, CUSTOMERS, fault)
    with pytest.raises(ConcurrencyError):
        catalog.replace_row(
            CUSTOMERS, "id", "c2", {**row, "region": "ours"},
            expect_snapshot_id=catalog.current_snapshot_id(CUSTOMERS), commit_properties={"loom.edit_id": "e"},
        )
    assert rows(config, CUSTOMERS)["c2"]["region"] == "theirs"


def test_a_bulk_append_is_settled_the_same_way(lake, monkeypatch):
    _, catalog, config = lake
    row = {**rows(config, CUSTOMERS)["c1"], "id": "c8"}
    timeout = CommitStateUnknownException("gateway timeout")

    on_commit(monkeypatch, catalog, CUSTOMERS, lands_then(timeout))
    catalog.append_batch(CUSTOMERS, [row], commit_properties={"loom.load_id": "same-file"})
    assert "c8" in rows(config, CUSTOMERS)

    # The same file again, and this one never lands. The earlier load carries the same id, and must
    # not be mistaken for it.
    on_commit(monkeypatch, catalog, CUSTOMERS, never_lands(timeout))
    with pytest.raises(UnknownOutcomeError):
        catalog.append_batch(CUSTOMERS, [row], commit_properties={"loom.load_id": "same-file"})
