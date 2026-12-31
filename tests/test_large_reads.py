"""A read held by `max_scan` is decoded a little at a time, and says what an ordinary one says."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")

import pyarrow as pa

import loom.catalog.pyiceberg_catalog as adapter
from loom.catalog import ScanTooLarge, open_catalogs

ROWS = 200_000
PLENTY = 10**9
WHEN = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def notes(project, monkeypatch):
    """One file of 200,000 rows in several row groups, partitioned, and a schema changed since."""
    from pyiceberg.partitioning import PartitionField, PartitionSpec
    from pyiceberg.schema import Schema
    from pyiceberg.transforms import IdentityTransform
    from pyiceberg.types import DecimalType, ListType, LongType, NestedField, StringType, TimestamptzType

    monkeypatch.setattr(adapter, "_STREAMED", 0)
    _, _, config = project
    catalog = open_catalogs(config)["local"]
    schema = Schema(
        NestedField(1, "id", LongType()),
        NestedField(2, "owner", StringType()),
        NestedField(3, "body", StringType()),
        NestedField(4, "price", DecimalType(12, 2)),
        NestedField(5, "at", TimestamptzType()),
        NestedField(6, "tags", ListType(7, StringType(), element_required=False)),
        NestedField(8, "region", StringType()),
    )
    catalog._impl.create_namespace_if_not_exists("big")
    table = catalog._impl.create_table(
        "big.notes",
        schema,
        partition_spec=PartitionSpec(PartitionField(8, 1000, IdentityTransform(), "region")),
        properties={"write.parquet.row-group-limit": "50000"},
    )
    owners = [None if i % 100 == 7 else f"o{i % 100}" for i in range(ROWS)]
    table.append(
        pa.table(
            {
                "id": pa.array(range(ROWS), pa.int64()),
                "owner": owners,
                "body": [f"{i} " + "x" * 90 for i in range(ROWS)],
                "price": pa.array(range(ROWS), pa.int32()).cast(pa.decimal128(12, 2)),
                "at": pa.array([WHEN] * ROWS, pa.timestamp("us", tz="UTC")),
                "tags": [["a", "b"] if i % 2 else None for i in range(ROWS)],
                "region": ["emea"] * ROWS,
            }
        )
    )
    with table.update_schema() as update:
        update.rename_column("body", "text")
        update.add_column("mood", StringType())
        update.move_first("at")
    return catalog


@pytest.mark.parametrize("columns", [None, ["text", "id"], ["mood"], ["mood", "tags"]])
@pytest.mark.parametrize(
    "predicates",
    [
        (),
        (("owner", "o3"),),
        (("owner", None),),
        (("owner", "o3"), ("region", "emea")),
        (("id", 123_456),),
        (("mood", None), ("owner", "o9")),
        (("mood", "glad"),),
        (("region", "apac"),),
    ],
)
def test_it_returns_what_an_ordinary_read_returns(notes, columns, predicates):
    held = notes.scan("big.notes", columns=columns, predicates=predicates, max_bytes=PLENTY)
    free = notes.scan("big.notes", columns=columns, predicates=predicates)
    assert held.column_names == free.column_names and held.num_rows == free.num_rows
    assert held.combine_chunks().equals(free.cast(held.schema).combine_chunks())


def decoded(monkeypatch):
    """How many rows Arrow was asked to decode, whether or not a filter then dropped them."""
    import pyarrow.parquet as pq

    seen = []
    real = pq.ParquetFile.iter_batches

    def counted(self, *args, **kwargs):
        for batch in real(self, *args, **kwargs):
            seen.append(batch.num_rows)
            yield batch

    monkeypatch.setattr(pq.ParquetFile, "iter_batches", counted)
    return seen


def test_a_read_that_does_not_fit_stops_near_the_start(notes, monkeypatch):
    seen = decoded(monkeypatch)
    with pytest.raises(ScanTooLarge, match="max_scan"):
        notes.scan("big.notes", max_bytes=3_000_000)
    assert sum(seen) <= 3 * adapter._ROWS_AT_A_TIME < ROWS


def test_only_the_rows_a_filter_keeps_count(notes):
    assert notes.scan("big.notes", predicates=(("owner", "o3"),), max_bytes=3_000_000).num_rows == ROWS // 100


def test_a_scan_asks_for_more_before_it_gives_up(notes):
    whole = notes.scan("big.notes", max_bytes=3_000_000, more=lambda: PLENTY)
    assert whole.num_rows == ROWS
    with pytest.raises(ScanTooLarge, match="4 MB"):
        notes.scan("big.notes", max_bytes=3_000_000, more=lambda: 4_000_000)


def test_parts_of_a_file_a_filter_rules_out_are_not_decoded(notes, monkeypatch):
    seen = decoded(monkeypatch)
    assert notes.scan("big.notes", predicates=(("id", 60_000),), max_bytes=PLENTY).num_rows == 1
    assert sum(seen) == 50_000


def test_deleted_rows_stay_deleted(notes):
    from pyiceberg.expressions import EqualTo

    notes._load("big.notes").delete(EqualTo("owner", "o3"))
    kept = notes.scan("big.notes", columns=["owner"], max_bytes=PLENTY)
    assert kept.num_rows == ROWS - ROWS // 100 and "o3" not in set(kept["owner"].to_pylist())
