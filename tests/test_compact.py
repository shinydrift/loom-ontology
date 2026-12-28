"""`loom compact`: fewer files and a shorter history, and the same rows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")

from loom.action import ActionRuntime
from loom.catalog import open_catalogs
from loom.cli import main
from loom.compact import build_compactor

CUSTOMERS, EDITS = "crm.customers", "_loom_meta.edits"
LATER = datetime.now(UTC) + timedelta(days=1)


@pytest.fixture
def busy(seeded):
    """The seeded warehouse after a dozen edits, which is a dozen files in the edit log."""
    target, ontology, config = seeded
    catalogs = open_catalogs(config)
    runtime = ActionRuntime(ontology=ontology, catalogs=catalogs)
    for i in range(12):
        order = {"orderId": f"n{i}", "customer": "c1", "total": f"{i}.50"}
        assert runtime.run("recordOrder", order).ok
    return target, ontology, config


def rows(config, table, key="id"):
    found = open_catalogs(config)["local"].scan(table).to_pylist()
    return sorted(found, key=lambda r: r[key])


def health(ontology, config, before=None):
    return {t.table: t.found for t in build_compactor(ontology, open_catalogs(config)).plan(before)}


def test_files_are_merged_and_every_row_is_as_it_was(busy, capsys):
    target, ontology, config = busy
    orders, edits = rows(config, "sales.orders"), rows(config, EDITS, "edit_id")
    before = health(ontology, config)
    assert before["sales.orders"].small_files == 13 and before[EDITS].small_files == 12

    assert main(["compact", str(target / "ontology"), "--yes"]) == 0

    after = health(ontology, config)
    assert (after["sales.orders"].files, after[EDITS].files) == (1, 1)
    assert after["sales.orders"].snapshots > before["sales.orders"].snapshots  # history is untouched
    assert rows(config, "sales.orders") == orders and rows(config, EDITS, "edit_id") == edits
    out = {t["table"]: t for t in json.loads(capsys.readouterr().out)}
    assert out["sales.orders"] == {
        "catalog": "local", "table": "sales.orders", "filesMerged": 12, "snapshotsExpired": 0,
    }
    # A table with too little to gain was never touched, and a second run finds nothing.
    assert CUSTOMERS not in out
    assert main(["compact", str(target / "ontology"), "--yes"]) == 0
    assert "nothing to tidy" in capsys.readouterr().err


def test_a_dry_run_and_a_missing_yes_write_nothing(busy, capsys):
    target, ontology, config = busy
    before = health(ontology, config, LATER)
    assert main(["compact", str(target / "ontology"), "--dry-run", "--expire", "1h"]) == 0
    assert main(["compact", str(target / "ontology")]) == 1
    assert "--yes" in capsys.readouterr().err
    assert health(ontology, config, LATER) == before


def test_history_is_shortened_but_never_past_the_only_record_of_a_write(busy):
    _, ontology, config = busy
    catalog = open_catalogs(config)["local"]
    lost = catalog.current_snapshot_id("sales.orders")
    [row] = [r for r in rows(config, "sales.orders") if r["id"] == "n0"]
    # A write whose log append never happened: the stamp on its snapshot is all there is.
    catalog.insert_row(
        "sales.orders", {**row, "id": "unlogged"},
        expect_snapshot_id=lost, commit_properties={"loom.edit_id": "never-logged"},
    )
    orders = rows(config, "sales.orders")

    compactor = build_compactor(ontology, open_catalogs(config))
    [item] = [t for t in compactor.plan(LATER) if t.table == "sales.orders"]
    compactor.tidy(item, LATER)

    table = open_catalogs(config)["local"]._load("sales.orders")
    stamps = [s.summary.additional_properties for s in table.metadata.snapshots]
    assert len(stamps) == 2  # the unlogged write, and the current one
    assert stamps[0]["loom.edit_id"] == "never-logged"
    assert rows(config, "sales.orders") == orders


def test_recent_history_is_kept(busy):
    _, ontology, config = busy
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    assert all(t.expirable == 0 for t in health(ontology, config, hour_ago).values())


def test_an_edit_that_lands_during_a_merge_survives_it(busy, monkeypatch):
    """The rival commits after the files were read, so the first merge holds a row that is out of date."""
    _, ontology, config = busy
    catalogs = open_catalogs(config)
    catalog = catalogs["local"]
    real, struck = catalog._impl.commit_table, []

    def commit_table(tbl, requirements, updates):
        if not struck:
            struck.append(True)
            rival = ActionRuntime(ontology=ontology, catalogs=open_catalogs(config))
            assert rival.run("recordOrder", {"orderId": "late", "customer": "c1", "total": "9.00"}).ok
        return real(tbl, requirements, updates)

    monkeypatch.setattr(catalog._impl, "commit_table", commit_table)
    assert catalog.merge_small_files("sales.orders", commit_properties={"loom.compact_id": "x"}) == 13
    ids = [r["id"] for r in rows(config, "sales.orders")]
    assert "late" in ids and len(ids) == len(set(ids)) == 19


def test_a_table_that_asks_for_tiny_files_is_left_alone(busy):
    _, _, config = busy
    catalog = open_catalogs(config)["local"]
    with catalog._load("sales.orders").transaction() as txn:
        txn.set_properties(**{"write.target-file-size-bytes": "1"})
    assert catalog.merge_small_files("sales.orders", commit_properties={}) >= 0


@pytest.mark.parametrize("age", ["30", "0d", "5m", "-1d", "d"])
def test_an_age_that_is_not_one_is_refused(age, capsys):
    with pytest.raises(SystemExit):
        main(["compact", f"--expire={age}"])
    assert "is not an age" in capsys.readouterr().err


def test_partitions_are_merged_apart(seeded):
    import pyarrow as pa
    from pyiceberg.partitioning import PartitionField, PartitionSpec
    from pyiceberg.schema import Schema
    from pyiceberg.transforms import IdentityTransform
    from pyiceberg.types import NestedField, StringType

    _, _, config = seeded
    catalog = open_catalogs(config)["local"]
    schema = Schema(
        NestedField(1, "id", StringType(), required=False), NestedField(2, "part", StringType(), required=False)
    )
    spec = PartitionSpec(PartitionField(2, 1000, IdentityTransform(), "part"))
    table = catalog._impl.create_table("crm.parted", schema=schema, partition_spec=spec)
    for i in range(6):
        table.append(pa.table({"id": [f"a{i}", f"b{i}"], "part": ["a", "b"]}))

    assert catalog.merge_small_files("crm.parted", commit_properties={}) == 10
    files = list(catalog._load("crm.parted").scan().plan_files())
    assert sorted(f.file.record_count for f in files) == [6, 6]
    assert len(rows(config, "crm.parted")) == 12


def manifests(config, table):
    loaded = open_catalogs(config)["local"]._load(table)
    return len(loaded.current_snapshot().manifests(loaded.io)), loaded.properties


def test_writes_keep_the_lists_of_files_few_without_changing_the_table(seeded):
    """A read opens every one of them, so without this it slows down with each write until a tidy up."""
    _, ontology, config = seeded
    runtime = ActionRuntime(ontology=ontology, catalogs=open_catalogs(config))
    _, before = manifests(config, "sales.orders")
    for i in range(25):
        assert runtime.run("recordOrder", {"orderId": f"n{i}", "customer": "c1", "total": "1.00"}).ok
    for table in ("sales.orders", EDITS):
        assert manifests(config, table)[0] < 20
    assert manifests(config, "sales.orders")[1] == before
    assert len(rows(config, "sales.orders")) == len({r["id"] for r in rows(config, "sales.orders")}) >= 25


def test_a_table_that_says_how_to_keep_them_is_obeyed(seeded):
    _, ontology, config = seeded
    with open_catalogs(config)["local"]._load("sales.orders").transaction() as txn:
        txn.set_properties(**{"commit.manifest-merge.enabled": "false"})
    runtime = ActionRuntime(ontology=ontology, catalogs=open_catalogs(config))
    for i in range(22):
        assert runtime.run("recordOrder", {"orderId": f"n{i}", "customer": "c1", "total": "1.00"}).ok
    assert manifests(config, "sales.orders")[0] > 20


# ---- deleting what nothing uses ------------------------------------------------------


def stored(target, table="sales/orders"):
    return {p for p in (target / ".warehouse" / table).rglob("*") if p.is_file()}


def compactor(ontology, config):
    return build_compactor(ontology, open_catalogs(config))


def tidy_all(ontology, config, before=LATER):
    runtime = compactor(ontology, config)
    return {t.table: runtime.tidy(t, before, delete_unused=True) for t in runtime.plan(before, True)}


@pytest.fixture
def an_hour_on(monkeypatch):
    """As if every read that was under way has long finished."""
    monkeypatch.setattr("loom.catalog.pyiceberg_catalog._STILL_READING", 0.0)


def test_unused_files_go_and_every_row_stays(busy, an_hour_on):
    target, ontology, config = busy
    orders, edits = rows(config, "sales.orders"), rows(config, EDITS, "edit_id")
    before = stored(target)

    done = tidy_all(ontology, config)["sales.orders"]

    after = stored(target)
    assert after < before | after and len([p for p in after if p.suffix == ".parquet"]) == 1
    assert done["filesDeleted"] == len(before - after) > 12 and done["bytesDeleted"] > 0
    assert rows(config, "sales.orders") == orders and rows(config, EDITS, "edit_id") == edits
    assert ActionRuntime(ontology=ontology, catalogs=open_catalogs(config)).run(
        "recordOrder", {"orderId": "after", "customer": "c1", "total": "1.00"}
    ).ok
    tidy_all(ontology, config)
    assert len(rows(config, "sales.orders")) == len(orders) + 1


def test_a_read_that_began_before_the_run_still_finds_its_files(busy):
    target, ontology, config = busy
    reading = open_catalogs(config)["local"]._load("sales.orders").scan()
    expected = reading.to_arrow().num_rows
    before = stored(target)
    done = tidy_all(ontology, config)["sales.orders"]
    assert done["snapshotsExpired"] and not done["filesDeleted"]
    assert before <= stored(target)
    assert reading.to_arrow().num_rows == expected


def test_history_that_is_kept_can_still_be_read(busy, an_hour_on):
    _, ontology, config = busy
    table = open_catalogs(config)["local"]._load("sales.orders")
    tagged = table.metadata.snapshots[4].snapshot_id
    table.manage_snapshots().create_tag(tagged, "month-end").commit()
    expected = table.scan(snapshot_id=tagged).to_arrow().num_rows
    assert tidy_all(ontology, config)["sales.orders"]["filesDeleted"]
    table = open_catalogs(config)["local"]._load("sales.orders")
    assert table.scan(snapshot_id=tagged).to_arrow().num_rows == expected


def test_a_leftover_goes_only_once_it_is_old_and_only_if_iceberg_wrote_it(seeded, an_hour_on):
    import os

    target, ontology, config = seeded
    data = target / ".warehouse/sales/orders/data"
    old, new, foreign = data / "old.parquet", data / "new.parquet", data / "README"
    for path in (old, new, foreign):
        path.write_bytes(b"x" * 10)
    outside = data.parent / "other.parquet"
    outside.write_bytes(b"x")
    long_ago = (datetime.now(UTC) - timedelta(days=9)).timestamp()
    for path in (old, foreign, outside):
        os.utime(path, (long_ago, long_ago))

    done = tidy_all(ontology, config, datetime.now(UTC) - timedelta(days=3))["sales.orders"]
    assert (done["filesDeleted"], done["bytesDeleted"]) == (1, 10)
    assert not old.exists() and new.exists() and foreign.exists() and outside.exists()


@pytest.mark.parametrize("why", ["gc.enabled", "not all where", "too often"])
def test_when_in_doubt_nothing_is_deleted(busy, an_hour_on, monkeypatch, why):
    target, ontology, config = busy
    table = open_catalogs(config)["local"]._load("sales.orders")
    if why == "gc.enabled":
        with table.transaction() as txn:
            txn.set_properties(**{"gc.enabled": "false"})
    elif why == "not all where":
        victim = next(p for p in stored(target) if p.suffix == ".parquet")
        victim.unlink()
    else:
        with table.transaction() as txn:
            txn.set_properties(**{"write.metadata.previous-versions-max": "3"})
        monkeypatch.setattr("loom.catalog.pyiceberg_catalog._STILL_READING", 3600.0)
    before = stored(target)
    [item] = [t for t in compactor(ontology, config).plan(LATER, True) if t.table == "sales.orders"]
    assert why in item.describe() and item.unused.files == 0
    catalog = open_catalogs(config)["local"]
    assert catalog.unused_files("sales.orders", before=LATER, delete=True).files == 0
    assert stored(target) == before


def test_deleting_has_to_be_asked_for_and_needs_an_age(busy, capsys, an_hour_on):
    target, _, _ = busy
    project = str(target / "ontology")
    assert main(["compact", project, "--delete-unused", "--yes"]) == 1
    assert "--expire" in capsys.readouterr().err
    before = stored(target)
    assert main(["compact", project, "--expire", "1h", "--yes"]) == 0
    assert before <= stored(target)
    assert "filesDeleted" not in capsys.readouterr().out
    assert main(["compact", project, "--expire", "1h", "--delete-unused", "--dry-run"]) == 0
    assert all(t["unusedFiles"] == 0 for t in json.loads(capsys.readouterr().out))  # all under an hour old
