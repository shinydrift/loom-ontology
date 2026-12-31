"""pyiceberg-backed implementation of the `Catalog` port.

One class serves both `iceberg-rest` and `iceberg-sql`: pyiceberg already abstracts the metastore
difference, so the only thing that varies is construction (see factory.py). Anything genuinely
catalog-specific belongs there, not here.

pyiceberg is imported lazily, inside methods, so that `import loom` and a structural
`loom validate` stay dependency-free — the spec module has no business requiring an Iceberg stack.
"""

from __future__ import annotations

import itertools
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .base import (
    EDIT_LOG_TABLE,
    LOAD_LOG_TABLE,
    SEQUENCE_LOG_TABLE,
    VECTOR_KEY_COLUMN,
    CatalogError,
    Column,
    ConcurrencyError,
    ScanTooLarge,
    SchemaEdit,
    TableSchema,
    UnknownOutcomeError,
    Unused,
    Upkeep,
    Version,
    vector_table,
)

_DECIMAL = re.compile(r"^decimal\((\d+),\s*(\d+)\)$")

_SETTLE_WAITS = (0.0, 0.5, 1.5)
"""Seconds before each look at a table whose commit went unanswered. See `_settle`."""

_SMALL_FILE = 16 * 1024 * 1024
_MERGED_FILE = 64 * 1024 * 1024
"""A merge stops taking files here. Above `_SMALL_FILE`, so a merged file is not merged again."""
_WORTH_MERGING = 5
_MERGE_ATTEMPTS = 5

_STILL_READING = 3600.0
"""Seconds a file is kept after the table stopped needing it, for reads that began before that."""

_FEW_MANIFESTS = {"commit.manifest-merge.enabled": "true", "commit.manifest.min-count-to-merge": "20"}
"""Iceberg's own settings for gathering its lists of files. See `_gather_manifests`."""

_WRITTEN_BY_ICEBERG = (".parquet", ".avro", ".metadata.json")
"""The only names `unused_files` considers. Anything else in the folder is somebody else's."""

_MAIN = "main"
"""The branch every Loom write targets. Loom has no branch or tag vocabulary — `scan` reads the
table, so the ref a write must be asserted against is the one a read would have seen."""


def canonical_iceberg_type(t: object) -> str:
    """pyiceberg's spelling -> the spelling `PropType.iceberg_type()` produces.

    Only `decimal` actually differs (pyiceberg renders `decimal(12, 2)`), but normalizing all of
    them through one function keeps the comparison in physical validation a plain string equality
    and gives a single place to fix the next divergence."""
    return str(t).replace(" ", "")


def iceberg_type(canonical: str, element_id: int | None = None):
    """The inverse: the type system's spelling -> a pyiceberg type object, for DDL.

    Only the spellings `PropType.iceberg_type()` can produce are here, plus the two the physical
    side already tolerates on a column Loom didn't create (`float`, naive `timestamp`), plus
    `list<float>`, which `PropType` cannot produce at all. Anything else is a bug above this line
    rather than a user error, but it still gets a message that names the spelling instead of a
    KeyError.

    **`list<float>` is here without being in `ALL_KINDS`, and that gap is deliberate.** No property
    may declare it — spec §2's kinds are unchanged, and a spec that could say `type: list<float>`
    would be a spec that can hand Loom a vector, which is the whole thing `semantic:` exists not to
    be. It is reachable only from `embed.store`'s column list, for a table in `_loom_meta` no spec
    names. The type system stays the set of things an *ontology* can say; this function is the set of
    things *Loom* can create, and this milestone is the first time those differ.

    `element_id` is required for the list and refused for everything else. Iceberg gives every
    nested field an id of its own out of the same space as the top-level ones, so the caller
    allocating ids is the only thing that can know which one is free — see `create_table`."""
    from pyiceberg import types as t

    if canonical == "list<float>":
        if element_id is None:  # pragma: no cover - every caller allocates one
            raise CatalogError(
                "'list<float>' needs an element field id — Iceberg numbers nested fields out of the "
                "same space as top-level ones, so only the caller assigning ids knows which is free"
            )
        # `element_required=True`: a null *inside* a vector is not a sparse embedding, it is a
        # corrupt one, and `array_cosine_similarity` has no answer for it. A row with no vector at
        # all is spelled by the column being null, which the column being optional already allows.
        return t.ListType(element_id=element_id, element_type=t.FloatType(), element_required=True)

    simple = {
        "string": t.StringType,
        "boolean": t.BooleanType,
        "int": t.IntegerType,
        "long": t.LongType,
        "float": t.FloatType,
        "double": t.DoubleType,
        "date": t.DateType,
        "time": t.TimeType,
        "timestamp": t.TimestampType,
        "timestamptz": t.TimestamptzType,
    }
    if canonical in simple:
        return simple[canonical]()
    m = _DECIMAL.match(canonical)
    if m:
        return t.DecimalType(int(m.group(1)), int(m.group(2)))
    raise CatalogError(f"no Iceberg type for '{canonical}'")


def _namespace_of(table: str) -> str:
    """`crm.customers` -> `crm`; `a.b.c` -> `a.b`. Everything but the last segment, because
    Iceberg namespaces nest and only the final element names the table."""
    head, _, _ = table.rpartition(".")
    return head


_STREAMED = 1_000_000
"""Files under this many bytes are read whole: decoding one takes less than opening it with care."""

_ROWS_AT_A_TIME = 16_384


def _read_within(scan: Any, max_bytes: int, table: str, more: Callable[[], int] | None = None) -> Any:
    """`scan.to_arrow()`, held to `max_bytes`. See `_read_files`."""
    return _read_files(
        scan.table_metadata, scan.io, scan.projection(), scan.row_filter, scan.plan_files(), table,
        max_bytes, case_sensitive=scan.case_sensitive, limit=scan.limit, more=more,
    )


def _read_files(
    meta: Any, io: Any, columns: Any, row_filter: Any, files: Any, table: str, max_bytes: int,
    *, case_sensitive: bool = True, limit: int | None = None, more: Callable[[], int] | None = None,
) -> Any:
    """The rows of some of a table's files, given up on as soon as the rows it keeps pass `max_bytes`.

    Counted where each file is decoded, batch by batch and across the threads doing it. That is only
    in time if a file is also *decoded* batch by batch, and pyiceberg decodes one well ahead of
    whoever is reading: a filter that kept 23 MB of a large table took 1.2 GB on the way. So files of
    any size are streamed here instead."""
    from pyiceberg.io.pyarrow import ArrowScan
    from pyiceberg.manifest import FileFormat

    lock, read = threading.Lock(), [0]

    def check() -> None:
        nonlocal max_bytes
        if read[0] > max_bytes and more is not None:
            max_bytes = more()
        if read[0] > max_bytes:
            raise ScanTooLarge(
                f"this read was stopped: it needs more than {max_bytes / 10**6:.0f} MB of '{table}' in "
                f"memory, the most this deployment allows one read (engine.options.max_scan). A filter "
                f"for an exact value reads less"
            )

    class Metered(ArrowScan):
        def _batches(self, task: Any, deletes_per_file: Any) -> Any:
            file = task.file
            if (
                file.file_format != FileFormat.PARQUET
                or file.file_size_in_bytes < _STREAMED
                or self._limit is not None
                or deletes_per_file.get(file.file_path)
            ):
                return super()._record_batches_from_scan_tasks_and_deletes([task], deletes_per_file)
            return _stream(self, file)

        def _record_batches_from_scan_tasks_and_deletes(self, tasks: Any, deletes_per_file: Any) -> Any:
            for task in tasks:
                check()  # another file may already have used up the room
                for batch in self._batches(task, deletes_per_file):
                    with lock:
                        read[0] += batch.nbytes
                    check()
                    yield batch

    return Metered(meta, io, columns, row_filter, case_sensitive, limit).to_table(files)


def _differing(old: Any, new: Any, key: str) -> list[tuple[dict | None, dict | None]]:
    """The rows two Arrow tables disagree about, matched by `key`.

    Compared a column at a time, and only rows that differ become Python objects: one changed row in
    a large file means reading that file twice, and most of it says the same thing both times."""
    import pyarrow as pa
    import pyarrow.compute as pc

    where = pc.index_in(old[key], value_set=new[key].combine_chunks())
    stayed = pc.is_valid(where)
    was, now = old.filter(stayed), new.take(where.drop_null())
    differs = pa.chunked_array([pa.repeat(pa.scalar(False), was.num_rows)])
    for name in was.column_names:
        a, b = was[name], now[name]
        # Null equals null here, and NaN equals NaN, or every rewritten file would report them. The
        # second half is what keeps a null and a NaN apart.
        both = pc.and_(pc.is_null(a, nan_is_null=True), pc.is_null(b, nan_is_null=True))
        same = pc.or_(pc.fill_null(pc.equal(a, b), False), both)
        same = pc.and_(same, pc.equal(pc.is_valid(a), pc.is_valid(b)))
        differs = pc.or_(differs, pc.invert(same))
    out = [*zip(was.filter(differs).to_pylist(), now.filter(differs).to_pylist(), strict=True)]
    out += [(row, None) for row in old.filter(pc.invert(stayed)).to_pylist()]
    came = pc.invert(pc.is_in(new[key], value_set=old[key].combine_chunks()))
    out += [(None, row) for row in new.filter(came).to_pylist()]
    return sorted(out, key=lambda pair: _sortable((pair[1] or pair[0])[key]))


def _sortable(key: Any) -> tuple[bool, Any]:
    return key is not None, 0 if key is None else key


def _stream(scan: Any, file: Any) -> Any:
    """One Parquet file's rows under an `ArrowScan`'s filter and columns, a few thousand at a time.

    pyiceberg's own `_task_to_record_batches`, except that it asks Arrow for the file through a
    reader that decodes as it goes. Everything that decides *which* rows and columns, and how an old
    file fits a schema that has since changed, is still pyiceberg's."""
    import pyarrow as pa
    import pyarrow.dataset as ds
    import pyarrow.parquet as pq
    from pyiceberg.expressions import AlwaysTrue
    from pyiceberg.expressions.visitors import bind, translate_column_names
    from pyiceberg.io.pyarrow import (
        _get_column_projection_values,
        _to_requested_schema,
        expression_to_pyarrow,
        pyarrow_to_schema,
    )
    from pyiceberg.schema import prune_columns

    meta, wanted = scan._table_metadata, scan._projected_schema
    downcast = scan._downcast_ns_timestamp_to_us
    if downcast is None:
        downcast = meta.format_version <= 2
    with scan._io.new_input(file.file_path).open() as source:
        fragment = ds.ParquetFileFormat().make_fragment(source)
        schema = pyarrow_to_schema(
            fragment.physical_schema,
            meta.name_mapping(),
            downcast_ns_timestamp_to_us=downcast,
            format_version=meta.format_version,
        )
        missing = _get_column_projection_values(
            file, wanted, meta.schema(), meta.specs().get(file.spec_id), schema.field_ids
        )
        keep = None
        if scan._bound_row_filter != AlwaysTrue():
            translated = translate_column_names(
                scan._bound_row_filter,
                schema,
                case_sensitive=scan._case_sensitive,
                projected_field_values=missing,
            )
            keep = expression_to_pyarrow(bind(schema, translated, case_sensitive=scan._case_sensitive), schema)
            fragment = fragment.subset(filter=keep, schema=fragment.physical_schema)
        found = prune_columns(schema, scan._projected_field_ids, select_full_types=False)
        batches = pq.ParquetFile(source, buffer_size=2**20, pre_buffer=False).iter_batches(
            batch_size=_ROWS_AT_A_TIME,
            row_groups=[group.id for group in fragment.row_groups],
            columns=[column.name for column in found.columns],
        )
        for batch in batches:
            rows = pa.Table.from_batches([batch])
            if keep is not None:
                rows = rows.filter(keep)
            if not rows.num_rows:
                continue
            yield _to_requested_schema(
                wanted,
                found,
                rows.combine_chunks().to_batches()[0],
                downcast_ns_timestamp_to_us=downcast,
                projected_missing_fields=missing,
                allow_timestamp_tz_mismatch=True,
            )


@dataclass
class PyIcebergCatalog:
    """Adapts a constructed pyiceberg catalog to every port in `base.py`.

    One class implements all ten because pyiceberg can do all ten; that is not the same as the
    ports being one port. What each *caller* is handed is decided by which of `writer_for` /
    `row_writer_for` / `bulk_writer_for` / `edit_log_writer_for` / `load_log_writer_for` /
    `sequence_log_writer_for` / `vector_writer_for` / `upkeep_writer_for` it asked, and the type it holds is what bounds
    what it can do."""

    name: str
    _impl: Any
    _schema_cache: dict[str, TableSchema] = field(default_factory=dict, repr=False)

    def table_exists(self, table: str) -> bool:
        try:
            return bool(self._impl.table_exists(table))
        except Exception:
            # Some catalog implementations raise rather than returning False for a missing
            # namespace. For an existence check that is the same answer.
            return False

    def describe(self, table: str) -> TableSchema:
        cached = self._schema_cache.get(table)
        if cached is not None:
            return cached
        tbl = self._load(table)
        columns = {
            f.name: Column(
                name=f.name,
                iceberg_type=canonical_iceberg_type(f.field_type),
                required=bool(f.required),
                field_id=f.field_id,
            )
            for f in tbl.schema().fields
        }
        schema = TableSchema(table=table, columns=columns)
        self._schema_cache[table] = schema
        return schema

    def scan(
        self,
        table: str,
        columns: Sequence[str] | None = None,
        predicates: Sequence[tuple[str, Any]] = (),
        limit: int | None = None,
        max_bytes: int | None = None,
        more: Callable[[], int] | None = None,
    ) -> Any:
        tbl = self._load(table)
        kwargs: dict[str, Any] = {}
        if columns:
            # The primary key column may not be in the projection but can still be needed to
            # join or to filter, so callers pass everything they reference — we just honor it.
            kwargs["selected_fields"] = tuple(columns)
        row_filter = self._row_filter(predicates)
        if row_filter is not None:
            kwargs["row_filter"] = row_filter
        if limit is not None:
            kwargs["limit"] = limit
        try:
            scan = tbl.scan(**kwargs)
            return scan.to_arrow() if max_bytes is None else _read_within(scan, max_bytes, table, more)
        except ScanTooLarge:
            raise
        except Exception as e:  # pragma: no cover - depends on live storage
            raise CatalogError(f"scan of '{table}' in catalog '{self.name}' failed: {e}") from e

    def current_snapshot_id(self, table: str) -> int | None:
        snapshot = self._load(table).current_snapshot()
        return snapshot.snapshot_id if snapshot is not None else None

    def history(self, table: str) -> tuple[tuple[Version, ...], bool]:
        tbl = self._load(table)
        # By id once, as looking each one up walks through all of them.
        kept = {s.snapshot_id: s for s in tbl.metadata.snapshots}
        found, at = [], tbl.current_snapshot()
        while at is not None:
            found.append(at)
            at = kept.get(at.parent_snapshot_id)
        # Expiry can leave the oldest one without a parent, just like the first. But Iceberg numbers a
        # table's commits, and not in its first format, where it is not known.
        is_all = not found or found[-1].sequence_number == 1
        return tuple(_version(s) for s in reversed(found)), is_all

    def versions(self, table: str, since: int | None) -> tuple[Version, ...] | None:
        tbl = self._load(table)
        found, at = [], tbl.current_snapshot()
        while at is not None and at.snapshot_id != since:
            found.append(_version(at))
            if at.parent_snapshot_id is None:
                return tuple(reversed(found)) if since is None else None
            at = tbl.snapshot_by_id(at.parent_snapshot_id)
            if at is None:  # expired
                return None
        # An empty table asked about from a snapshot it no longer has was made anew.
        return None if at is None and since is not None else tuple(reversed(found))

    def changed_rows(
        self,
        table: str,
        key_column: str,
        columns: Sequence[str],
        *,
        before: int | None,
        after: int | None,
        keys: Sequence[Any] | None = None,
        max_bytes: int | None = None,
        more: Callable[[], int] | None = None,
    ) -> list[tuple[dict[str, Any] | None, dict[str, Any] | None]]:
        from pyiceberg.expressions import AlwaysTrue
        from pyiceberg.io.pyarrow import ArrowScan

        tbl = self._load(table)
        rows = AlwaysTrue() if keys is None else self._keys_filter(key_column, keys)

        def files(snapshot: int | None) -> dict[Any, Any]:
            if snapshot is None:
                return {}
            # A file whose rows were deleted beside it is not the file it was before.
            return {
                (task.file.file_path, frozenset((d.file_path, d.record_count) for d in task.delete_files)): task
                for task in tbl.scan(row_filter=rows, snapshot_id=snapshot).plan_files()
            }

        try:
            had, has = files(before), files(after)
            # Both sides through today's columns, so a renamed or added one is no difference by itself.
            wanted = tbl.schema().select(*dict.fromkeys((key_column, *columns)))
            used, sides = 0, []
            for mine, other in ((had, has), (has, had)):
                tasks = [mine[name] for name in mine.keys() - other.keys()]
                if max_bytes is None:
                    side = ArrowScan(tbl.metadata, tbl.io, wanted, rows).to_table(tasks)
                else:
                    side = _read_files(
                        tbl.metadata, tbl.io, wanted, rows, tasks, table, max_bytes - used,
                        more=more and (lambda used=used: more() - used),
                    )
                    used += side.nbytes
                sides.append(side)
            old, new = sides
            return _differing(old, new.cast(old.schema), key_column)
        except ScanTooLarge:
            raise
        except Exception as e:
            raise CatalogError(
                f"could not compare snapshots {before} and {after} of '{table}' in catalog '{self.name}': {e}"
            ) from e

    def _row_filter(self, predicates: Sequence[tuple[str, Any]]):
        """Lower equality pairs to a pyiceberg expression for file/row-group pruning.

        `IsNull` rather than `EqualTo` for None: Iceberg equality against null never matches,
        which would silently return no rows instead of the null-valued ones."""
        if not predicates:
            return None
        from pyiceberg.expressions import And, EqualTo, IsNull

        terms = [IsNull(col) if val is None else EqualTo(col, val) for col, val in predicates]
        expr = terms[0]
        for t in terms[1:]:
            expr = And(expr, t)
        return expr

    def _load(self, table: str):
        try:
            return self._impl.load_table(table)
        except Exception as e:
            raise CatalogError(f"table '{table}' not found in catalog '{self.name}': {e}") from e

    # --- CatalogWriter -------------------------------------------------------------------
    # Every method below invalidates the introspection cache for the table it touched. A cache
    # that outlives the DDL that stales it is how an `apply` reports a column it never added.

    def ensure_namespace(self, table: str) -> bool:
        namespace = _namespace_of(table)
        if not namespace:
            return False
        try:
            if self._impl.namespace_exists(namespace):
                return False
            self._impl.create_namespace(namespace)
        except Exception as e:
            raise CatalogError(
                f"could not create namespace '{namespace}' in catalog '{self.name}': {e}"
            ) from e
        return True

    def create_table(
        self, table: str, columns: Sequence[Column], properties: Mapping[str, str] = {}
    ) -> None:
        from pyiceberg.schema import Schema
        from pyiceberg.types import NestedField

        # Field ids are assigned here, densely and in declaration order, because this table has no
        # history for them to be compatible with yet. Every later change goes through
        # `alter_table`, where pyiceberg assigns the next id itself — Loom must never reuse one.
        #
        # Nested ids continue the same run, above every top-level one, rather than interleaving with
        # them. That keeps this loop's "the id is the position" property true for the columns a
        # reader can see, and it is why the element ids are allocated from a counter that starts past
        # the last column instead of from `i`.
        nested = itertools.count(len(columns) + 1)
        schema = Schema(
            *(
                NestedField(
                    field_id=i,
                    name=col.name,
                    field_type=iceberg_type(
                        col.iceberg_type,
                        element_id=next(nested) if col.iceberg_type.startswith("list<") else None,
                    ),
                    required=col.required,
                )
                for i, col in enumerate(columns, start=1)
            )
        )
        try:
            self._impl.create_table(table, schema=schema, properties=dict(properties))
        except Exception as e:
            raise CatalogError(f"could not create table '{table}' in catalog '{self.name}': {e}") from e
        self._schema_cache.pop(table, None)

    def alter_table(
        self, table: str, edits: Sequence[SchemaEdit], properties: Mapping[str, str] = {}
    ) -> None:
        if not edits and not properties:
            return
        tbl = self._load(table)
        try:
            # One transaction for the schema edits *and* the properties: Iceberg commits a single
            # new metadata version, so a reader either sees the whole migration or none of it.
            # This is as atomic as apply gets — Iceberg has no cross-table transaction, which is
            # why the executor above sequences tables and reports what landed.
            with tbl.transaction() as txn:
                if properties:
                    txn.set_properties(**dict(properties))
                with txn.update_schema() as update:
                    # `UpdateSchema` resolves every `path=` against the schema the transaction
                    # opened with, not against the edits accumulated so far — so after a rename,
                    # a promotion of that same column must *still* name the old column, and asking
                    # for the new one raises "Could not find field with name ...". This map is that
                    # translation, and it is why `alter_table` requires renames to arrive first.
                    renamed: dict[str, str] = {}
                    for edit in edits:
                        self._edit(update, edit, renamed)
        except Exception as e:
            raise CatalogError(f"could not alter '{table}' in catalog '{self.name}': {e}") from e
        self._schema_cache.pop(table, None)

    def _edit(self, update: Any, edit: SchemaEdit, renamed: dict[str, str]) -> None:
        col = edit.column
        # Everything but `add` addresses a column that already exists, so it goes through the
        # pre-rename name when this batch has renamed it. `add` never does — the whole point of an
        # add is that no field is there yet.
        path = renamed.get(col.name, col.name)
        if edit.op == "add":
            # Never `required=True`: pyiceberg rejects it without allow_incompatible_changes, and
            # so does Loom — an added required column is classified breaking and never reaches here.
            update.add_column(path=col.name, field_type=iceberg_type(col.iceberg_type))
        elif edit.op == "rename":
            update.rename_column(edit.renamed_from, col.name)
            renamed[col.name] = edit.renamed_from
        elif edit.op == "promote":
            update.update_column(path=path, field_type=iceberg_type(col.iceberg_type))
        elif edit.op == "relax":
            update.make_column_optional(path)
        else:  # pragma: no cover - the executor builds these, so this is a programming error
            raise CatalogError(f"unsupported schema edit '{edit.op}' on column '{col.name}'")

    def append_rows(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        tbl = self._load(table)
        self._gather_manifests(tbl)
        try:
            tbl.append(self._batch(tbl, rows))
        except Exception as e:
            raise CatalogError(f"could not append to '{table}' in catalog '{self.name}': {e}") from e

    @staticmethod
    def _batch(tbl: Any, rows: Sequence[Mapping[str, Any]]):
        """Rows to an Arrow table, against the table's *own* schema.

        Never one inferred from the values: inference would turn an all-null column into a
        null-typed one and an int into an int64, and the write would be rejected for a mismatch
        that says nothing about what the caller got wrong. It is also what carries a column whose
        type Loom has no name for — a `list`, a `struct` — straight back out again, because the
        conversion is driven by the physical schema rather than by anything the ontology knows."""
        import pyarrow as pa
        from pyiceberg.io.pyarrow import schema_to_pyarrow

        return pa.Table.from_pylist([dict(r) for r in rows], schema=schema_to_pyarrow(tbl.schema()))

    # --- RowWriter -----------------------------------------------------------------------
    # One row, addressed by key. No batch verb and no predicate: the spec's single-object boundary
    # is enforced here by the absence of a way to express anything wider. Every verb goes through
    # `_guarded`, so there is no path through this class that writes a row without asserting the
    # snapshot its caller read — and every verb passes `commit_properties` down to pyiceberg as
    # `snapshot_properties`, so the record of *who* wrote and *why* lands in the summary of the very
    # snapshot the write produces. That is the only attribution here that is atomic with the write;
    # the edit-log row below is a separate commit and is honest about it.

    def insert_row(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        expect_snapshot_id: int | None,
        commit_properties: Mapping[str, str],
    ) -> None:
        with self._guarded(table, expect_snapshot_id, "insert into", commit_properties) as (tbl, txn):
            txn.append(self._batch(tbl, [row]), snapshot_properties=dict(commit_properties))

    def replace_row(
        self,
        table: str,
        key_column: str,
        key_value: Any,
        row: Mapping[str, Any],
        *,
        expect_snapshot_id: int | None,
        commit_properties: Mapping[str, str],
    ) -> None:
        with self._guarded(table, expect_snapshot_id, "replace a row in", commit_properties) as (tbl, txn):
            # `overwrite` inside a transaction *is* the equality-delete plus append: pyiceberg
            # drops or rewrites the files matching the filter and adds the new row, and the whole
            # thing lands as one Iceberg commit. A reader sees the old row or the new one — never
            # neither, and never both.
            txn.overwrite(
                self._batch(tbl, [row]),
                overwrite_filter=self._key_filter(key_column, key_value),
                snapshot_properties=dict(commit_properties),
            )

    def delete_row(
        self,
        table: str,
        key_column: str,
        key_value: Any,
        *,
        expect_snapshot_id: int | None,
        commit_properties: Mapping[str, str],
    ) -> None:
        with self._guarded(table, expect_snapshot_id, "delete a row from", commit_properties) as (_tbl, txn):
            txn.delete(
                delete_filter=self._key_filter(key_column, key_value),
                snapshot_properties=dict(commit_properties),
            )

    @contextmanager
    def _guarded(
        self, table: str, expect_snapshot_id: int | None, doing: str, stamp: Mapping[str, str] = {}
    ):
        """One row write, as one Iceberg commit that asserts the snapshot its caller read.

        The assertion is a `TableRequirement` on the transaction, not a comparison in this process,
        and that distinction is the whole of the port's promise. pyiceberg hands the requirements to
        the catalog with the updates; the catalog validates them against metadata it re-reads
        itself and then swaps the metadata pointer conditionally on the location it validated
        against. A commit that lands in between loses. There is no window here to narrow.

        Two orderings are load-bearing:

        - The requirement is staged **before** the caller's write op. pyiceberg keeps at most one
          requirement per type, first one in winning, and every snapshot-producing update stages an
          `AssertRefSnapshotId` of its own carrying the snapshot the *transaction* opened at. Going
          first is what replaces that with the snapshot the *read* saw — the difference between
          asserting against a table we loaded a microsecond ago and asserting against the row we
          actually evaluated the rules on.
        - The staged requirement is re-checked before the commit. That guarantee rests on a
          library's deduplication rule, so if a pyiceberg release ever changes it the write must
          fail loudly rather than quietly commit under the weaker assertion.
        """
        from pyiceberg.exceptions import CommitFailedException
        from pyiceberg.table.update import AssertRefSnapshotId

        tbl = self._load(table)
        # `tbl.transaction()` bare rather than `with tbl.transaction()`: the context manager commits
        # on the way out, including on the way out of a failure, and the one thing every refusal here
        # has to promise is that nothing was written.
        txn = tbl.transaction()
        if not hasattr(txn, "_stage"):  # pragma: no cover - guards a pyiceberg API change
            raise CatalogError(
                f"refusing to write '{table}' in catalog '{self.name}': this pyiceberg cannot be "
                f"asked to assert a snapshot on a transaction, so the write would commit without a "
                f"concurrency check"
            )
        self._never_reassert(tbl, txn)
        self._gather_manifests(tbl)
        try:
            txn._stage((), (AssertRefSnapshotId(ref=_MAIN, snapshot_id=expect_snapshot_id),))
            yield tbl, txn
            self._still_asserted(txn, table, expect_snapshot_id)
        except CommitFailedException as e:  # the table had moved before anything was sent
            raise self._conflict(table, expect_snapshot_id, e) from e
        except CatalogError:
            raise
        except Exception as e:
            raise CatalogError(f"could not {doing} '{table}' in catalog '{self.name}': {e}") from e
        try:
            txn.commit_transaction()
        except Exception as e:
            self._settle(table, expect_snapshot_id, stamp, doing, e, asserted=True)

    @staticmethod
    def _gather_manifests(tbl: Any) -> None:
        """Have this commit fold the table's small manifests together once there are twenty.

        A commit adds a manifest, the list of the files it wrote, and a read opens every manifest to
        learn which files it needs. After a day of single row writes that took longer than reading
        the files did, and nothing a filter rules out made it shorter.

        A table that sets these properties itself keeps what it says. They are filled in on this copy
        of the metadata only, as in `_never_reassert`."""
        for name, value in _FEW_MANIFESTS.items():
            tbl.metadata.properties.setdefault(name, value)

    @staticmethod
    def _never_reassert(tbl: Any, txn: Any) -> None:
        """Stop pyiceberg answering a refused commit by asserting something else.

        From 0.12 it retries one itself, and on the way throws away every `AssertRefSnapshotId` and
        asserts whatever the table is at *now*. For a write that follows a read, that is the lost
        update `_guarded` exists to refuse: two creates of one key would both land. The retry that is
        safe reads the row again, and it is `ActionRuntime.run`'s.

        The step that re-asserts is replaced rather than the retry turned off, because by then the
        table has been read again, and that is the moment to notice a commit that did land. Ending on
        `CommitFailedException` makes pyiceberg delete the files it wrote, which would then be files
        the table is using; any other exception leaves them, and `_settle` finds the commit.

        The properties are changed on this copy of the metadata only and are never sent anywhere."""
        from pyiceberg.exceptions import CommitFailedException, CommitStateUnknownException
        from pyiceberg.table.update import AddSnapshotUpdate

        def refuse() -> None:
            ours = [u.snapshot.snapshot_id for u in txn._updates if isinstance(u, AddSnapshotUpdate)]
            if any(tbl.metadata.snapshot_by_id(i) is not None for i in ours):
                raise CommitStateUnknownException("refused, and yet the table holds it")
            raise CommitFailedException("the table moved, and this write is only valid against what was read")

        txn._rebuild_snapshot_updates = refuse
        tbl.metadata.properties.update(
            {"commit.retry.num-retries": "1", "commit.retry.min-wait-ms": "0", "commit.retry.total-timeout-ms": "60000"}
        )

    def _settle(
        self,
        table: str,
        base: int | None,
        stamp: Mapping[str, str],
        doing: str,
        cause: Exception,
        *,
        asserted: bool,
    ) -> None:
        """A commit raised. Return if it landed anyway; otherwise raise what is actually known.

        An error from a commit is not an answer. A gateway can time out after the catalog has swapped
        the metadata, and a lost reply that something in between sends again comes back as a refusal
        of a write that is already there. The table's history does answer: `stamp` went into the
        commit's own snapshot, so a snapshot newer than `base` carrying it is this write.

        `asserted` says the commit required the table to be at `base`. Then a table that has moved on
        without the stamp settles it the other way, because that commit can no longer land."""
        from pyiceberg import exceptions as ice

        failed = f"could not {doing} '{table}' in catalog '{self.name}': {cause}"
        refused = isinstance(cause, ice.CommitFailedException)
        rejected = (
            ice.BadRequestError, ice.UnauthorizedError, ice.ForbiddenError,
            ice.NoSuchTableError, ice.ValidationException,
        )
        if isinstance(cause, rejected):
            raise CatalogError(failed) from cause
        if stamp:
            # A refusal is looked up once. Anything else may still be on its way, so it gets a moment.
            for wait in (0.0,) if refused else _SETTLE_WAITS:
                time.sleep(wait)
                try:
                    tbl = self._load(table)
                except CatalogError:
                    continue
                if self._carries(tbl, base, stamp):
                    return
                head = tbl.current_snapshot()
                if asserted and (head.snapshot_id if head else None) != base:
                    raise self._conflict(table, base, cause) from cause
        if refused:
            # Every requirement on this transaction is about the table having moved — ours, and the
            # table-uuid one `commit_transaction` adds, which fails when the table was replaced
            # wholesale. The metastore's own "updated by another process" arrives here too.
            raise (self._conflict(table, base, cause) if asserted else CatalogError(failed)) from cause
        if not stamp:
            raise CatalogError(failed) from cause
        raise UnknownOutcomeError(
            f"'{table}' in catalog '{self.name}' did not confirm the write, so it may or may not have "
            f"happened: {cause}"
        ) from cause

    @staticmethod
    def _carries(tbl: Any, base: int | None, stamp: Mapping[str, str]) -> bool:
        """Whether a snapshot after `base` holds `stamp`. Stops at `base` because a stamp may repeat:
        a file loaded twice has one load id."""
        snapshot = tbl.current_snapshot()
        while snapshot is not None and snapshot.snapshot_id != base:
            summary = snapshot.summary.additional_properties if snapshot.summary else {}
            if all(summary.get(k) == v for k, v in stamp.items()):
                return True
            parent = snapshot.parent_snapshot_id
            snapshot = tbl.snapshot_by_id(parent) if parent is not None else None
        return False

    @staticmethod
    def _still_asserted(txn: Any, table: str, expected: int | None) -> None:
        from pyiceberg.table.update import AssertRefSnapshotId

        staged = [r for r in txn._requirements if isinstance(r, AssertRefSnapshotId)]
        if len(staged) == 1 and staged[0].ref == _MAIN and staged[0].snapshot_id == expected:
            return
        raise CatalogError(  # pragma: no cover - guards a pyiceberg API change
            f"refusing to write '{table}': the snapshot assertion for {expected!r} did not survive "
            f"onto the transaction (found {[(r.ref, r.snapshot_id) for r in staged]!r}). "
            f"pyiceberg's requirement handling has changed and this write would have committed "
            f"under a weaker check, or none"
        )

    def _conflict(self, table: str, expected: int | None, cause: Exception) -> ConcurrencyError:
        """The refusal, with the snapshot the table is at *now* attached as a diagnosis.

        Best-effort and deliberately not authoritative: it is read after the refusal, so on a busy
        table it may already be newer than the commit that actually won. It is there to tell an
        agent 'the table moved' apart from 'the table is moving constantly', not to be branched on.
        """
        try:
            found = self.current_snapshot_id(table)
        except CatalogError:  # pragma: no cover - the table was there a moment ago
            found = None
        return ConcurrencyError(
            f"'{table}' in catalog '{self.name}' moved between the read and the write "
            f"(expected snapshot {expected}, found {found}): {cause}",
            table=table,
            expected=expected,
            found=found,
        )

    # --- BulkWriter ----------------------------------------------------------------------
    # Many rows, one commit each. No DDL verb reaches this section — a batch that does not fit the
    # table's schema fails in `_batch`, which builds against the table's *own* schema, so a column
    # the table does not have is an error rather than a column quietly added.

    def append_batch(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        commit_properties: Mapping[str, str],
    ) -> None:
        """Every row, one commit, no assertion — `append_edit`'s shape at batch scale.

        Deliberately not routed through `_guarded`: there is no snapshot to assert because the
        caller read nothing and this appends over nothing, and manufacturing an expectation here
        would make two pipelines loading the same table refuse each other for a race neither can
        lose."""
        if not rows:
            return
        tbl = self._load(table)
        try:
            batch = self._batch(tbl, rows)
            txn = tbl.transaction()
            txn.append(batch, snapshot_properties=dict(commit_properties))
        except Exception as e:
            raise CatalogError(
                f"could not append {len(rows)} row(s) to '{table}' in catalog '{self.name}': {e}"
            ) from e
        opened = tbl.current_snapshot()
        try:
            txn.commit_transaction()
        except Exception as e:
            self._settle(
                table, opened.snapshot_id if opened else None, commit_properties,
                f"append {len(rows)} row(s) to", e, asserted=False,
            )

    def merge_batch(
        self,
        table: str,
        key_column: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        expect_snapshot_id: int | None,
        commit_properties: Mapping[str, str],
    ) -> None:
        """Equality-delete on the batch's keys plus an append of the batch, as one commit.

        The same thing `replace_row` does to one row, over a set of them: `overwrite` inside a
        transaction drops or rewrites the files matching the filter and adds the new rows, and the
        whole thing lands as one Iceberg commit. A reader sees the whole old set or the whole new
        one — never a mixture, and never a key twice."""
        if not rows:
            return
        with self._guarded(table, expect_snapshot_id, "merge rows into", commit_properties) as (tbl, txn):
            txn.overwrite(
                self._batch(tbl, rows),
                overwrite_filter=self._keys_filter(key_column, [r.get(key_column) for r in rows]),
                snapshot_properties=dict(commit_properties),
            )

    def replace_table(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        expect_snapshot_id: int | None,
        commit_properties: Mapping[str, str],
    ) -> None:
        """The table's whole contents become `rows`, as one commit.

        An empty batch takes the `delete` branch rather than the `overwrite` one, because an
        overwrite with nothing to write has no rows to derive an Arrow schema from and would either
        raise or quietly do nothing — and *quietly nothing* is the worst available answer to "make
        this table empty"."""
        from pyiceberg.expressions import AlwaysTrue

        with self._guarded(table, expect_snapshot_id, "replace the contents of", commit_properties) as (tbl, txn):
            if rows:
                txn.overwrite(
                    self._batch(tbl, rows),
                    overwrite_filter=AlwaysTrue(),
                    snapshot_properties=dict(commit_properties),
                )
            else:
                txn.delete(
                    delete_filter=AlwaysTrue(), snapshot_properties=dict(commit_properties)
                )

    @staticmethod
    def _keys_filter(key_column: str, values: Sequence[Any]):
        """`key_column IN (…)`, with nulls disjoined in rather than dropped.

        `_key_filter`'s rule at batch scale, and it matters more here: Iceberg's `In` never matches a
        null, exactly as SQL's `IN` does not, so a null key folded into the list would delete nothing
        while the append beside it added the row — turning a merge into a duplicate. The ingest
        runtime refuses a null key before it ever gets here; this stays correct anyway, because a
        port that is only safe when its caller is careful is not safe."""
        from pyiceberg.expressions import AlwaysFalse, In, IsNull, Or

        present = [v for v in values if v is not None]
        expr: Any = In(key_column, present) if present else AlwaysFalse()
        if len(present) != len(values):
            expr = IsNull(key_column) if isinstance(expr, AlwaysFalse) else Or(expr, IsNull(key_column))
        return expr

    # --- EditLogWriter -------------------------------------------------------------------

    def ensure_log(self, columns: Sequence[Column]) -> None:
        """The create half of `append_edit`, callable on its own so a deployment can prove it works.

        The one piece of DDL reachable from the action runtime, bounded by the port rather than by a
        check in here: neither method takes a table name, so `EDIT_LOG_TABLE` is the only thing
        either can ever create, or add an optional column to."""
        self._ensure_meta_table(EDIT_LOG_TABLE, columns)
        has = self.describe(EDIT_LOG_TABLE).columns
        self.alter_table(
            EDIT_LOG_TABLE, [SchemaEdit("add", c) for c in columns if not c.required and c.name not in has]
        )

    def append_edit(self, columns: Sequence[Column], row: Mapping[str, Any]) -> None:
        """One record into `EDIT_LOG_TABLE`, which `ensure_log` makes ready for it.

        Deliberately *not* routed through `_guarded`: there is no snapshot to assert, because the
        caller read nothing and this appends over nothing. Routing it there to reuse the plumbing
        would have manufactured an expectation nobody holds, and made the log table's own traffic
        able to refuse a write."""
        self.ensure_log(columns)
        self._append_meta_row(EDIT_LOG_TABLE, columns, row, "record an edit in")

    # --- LoadLogWriter -------------------------------------------------------------------

    def ensure_load_log(self, columns: Sequence[Column]) -> None:
        """`ensure_log` for the other log. Bounded by the port rather than by a check in here:
        neither verb takes a table name, so `LOAD_LOG_TABLE` is the only thing either can create."""
        self._ensure_meta_table(LOAD_LOG_TABLE, columns)

    def append_load(self, columns: Sequence[Column], row: Mapping[str, Any]) -> None:
        """One record into `LOAD_LOG_TABLE`, which this method creates if it is not there.

        Unguarded for `append_edit`'s reason: nothing was read, nothing is being written over, and
        routing it through `_guarded` would let the log table's own traffic refuse the record of a
        load that already committed."""
        self._append_meta_row(LOAD_LOG_TABLE, columns, row, "record a load in")

    # --- SequenceLogWriter ---------------------------------------------------------------

    def ensure_sequence_log(self, columns: Sequence[Column]) -> None:
        """`ensure_load_log` for the third log. Bounded by the port, not by a check in here."""
        self._ensure_meta_table(SEQUENCE_LOG_TABLE, columns)

    def append_sequence(self, columns: Sequence[Column], row: Mapping[str, Any]) -> None:
        """One record into `SEQUENCE_LOG_TABLE`, which this method creates if it is not there.

        Unguarded for `append_load`'s reason: nothing was read and nothing is being written over."""
        self._append_meta_row(SEQUENCE_LOG_TABLE, columns, row, "record a sequence in")

    # --- VectorWriter --------------------------------------------------------------------
    # Many rows, keyed, in a table this class derives from an object type name. The only section
    # here that both writes over existing rows *and* removes them — see `base.VectorWriter` for why
    # a plane of derived data gets verbs the two record planes are permanently denied.

    def ensure_vectors(self, object_type: str, columns: Sequence[Column]) -> None:
        self._ensure_meta_table(vector_table(object_type), columns)

    def merge_vectors(
        self,
        object_type: str,
        columns: Sequence[Column],
        rows: Sequence[Mapping[str, Any]],
        *,
        expect_snapshot_id: int | None,
    ) -> None:
        """`merge_batch` against a table nobody named, keyed on the column this port defines.

        The commit carries no properties, and that is the difference between derived data and a
        write. `merge_batch` stamps `loom.load_id` and an actor into its snapshot because somebody
        decided to load that batch and the record of who has to be atomic with it. Nothing was
        decided here: a vector is a function of text that is already in the lake, and the honest
        answer to *who wrote this* is the same reconcile that would write it again from scratch."""
        if not rows:
            return
        table = vector_table(object_type)
        self._ensure_meta_table(table, columns)
        with self._guarded(table, expect_snapshot_id, "merge vectors into") as (tbl, txn):
            txn.overwrite(
                self._batch(tbl, rows),
                overwrite_filter=self._keys_filter(VECTOR_KEY_COLUMN, [r.get(VECTOR_KEY_COLUMN) for r in rows]),
            )

    def delete_vectors(self, object_type: str, keys: Sequence[Any]) -> None:
        """The equality-delete half of a merge, with nothing appended after it.

        Deliberately not routed through `_guarded` — `append_batch`'s posture, arrived at from the
        other direction. There the caller read nothing; here the caller read nothing *its correctness
        depends on*, and an assertion would let a concurrent reconcile refuse an erasure.

        An empty `keys` returns without opening a transaction rather than deleting nothing, because
        `_keys_filter` renders it as `AlwaysFalse` and a commit that provably changes no row is a
        snapshot in the history saying an erasure happened. There was no erasure."""
        if not keys:
            return
        table = vector_table(object_type)
        try:
            # `self._impl` rather than `self.table_exists`, which is the read port's *existence
            # check* and swallows every exception to answer False. That is right for a probe and
            # catastrophic here: an unreachable metastore would read as "no sidecar", this would
            # return quietly, and the delete action that called it would report `applied` over a
            # vector that still exists. The one verb whose failure must be loud cannot be built on
            # the one method that cannot fail.
            present = bool(self._impl.table_exists(table))
        except Exception as e:
            raise CatalogError(
                f"could not determine whether '{table}' exists in catalog '{self.name}', so the "
                f"vectors it may hold cannot be shown to be gone: {e}"
            ) from e
        if not present:
            # Nothing was ever embedded for this type, so there is nothing to prune. Creating the
            # sidecar in order to delete from it would make a read-only reconcile write DDL.
            return
        tbl = self._load(table)
        try:
            tbl.delete(delete_filter=self._keys_filter(VECTOR_KEY_COLUMN, list(keys)))
        except Exception as e:
            raise CatalogError(
                f"could not delete {len(keys)} vector(s) from '{table}' in catalog "
                f"'{self.name}': {e}"
            ) from e

    # --- UpkeepWriter --------------------------------------------------------------------

    def upkeep(
        self, table: str, *, before: datetime | None, recorded: Mapping[str, Collection[str]]
    ) -> Upkeep:
        tbl = self._load(table)
        try:
            files = [task.file for task in tbl.scan().plan_files()]
            groups = self._small_groups(tbl)
        except Exception as e:
            raise CatalogError(f"could not look at the files of '{table}' in catalog '{self.name}': {e}") from e
        old, kept = self._expirable(tbl, before, recorded) if before else ([], 0)
        return Upkeep(
            files=len(files),
            small_files=sum(len(g) for g in groups),
            snapshots=len(tbl.metadata.snapshots),
            expirable=len(old),
            kept=kept,
        )

    def merge_small_files(self, table: str, *, commit_properties: Mapping[str, str]) -> int:
        """One commit per group, each asserting the snapshot its files were listed from.

        The rows are read back out of the files and written unchanged, so the one way this could do
        harm is a rival changing a row in between. That commit loses, and the group is planned again
        against the table as the rival left it."""
        gone = lost = stubborn = 0
        while True:
            tbl = self._load(table)
            groups = self._small_groups(tbl)[stubborn:]
            if not groups:
                return gone
            head = tbl.current_snapshot().snapshot_id
            try:
                fewer = self._merge_group(table, head, groups[0], commit_properties)
                gone += fewer
                lost = 0
                stubborn += not fewer
            except ConcurrencyError:
                lost += 1
                if lost == _MERGE_ATTEMPTS:
                    raise

    def _merge_group(
        self, table: str, head: int, tasks: list[Any], commit_properties: Mapping[str, str]
    ) -> int:
        from pyiceberg.expressions import AlwaysTrue
        from pyiceberg.io.pyarrow import ArrowScan, _dataframe_to_data_files

        with self._guarded(table, head, "merge the files of", commit_properties) as (tbl, txn):
            meta = tbl.metadata
            rows = ArrowScan(meta, tbl.io, tbl.schema(), AlwaysTrue()).to_table(tasks)
            expected = sum(t.file.record_count for t in tasks)
            if rows.num_rows != expected:
                raise CatalogError(
                    f"refusing to merge files of '{table}': they should hold {expected} row(s) and "
                    f"{rows.num_rows} were read"
                )
            merged = list(_dataframe_to_data_files(table_metadata=meta, df=rows, io=tbl.io))
            if len(merged) >= len(tasks):
                return 0  # the table asks for files this small, so there is nothing to gain
            with txn.update_snapshot(snapshot_properties=dict(commit_properties)).overwrite() as update:
                for task in tasks:
                    update.delete_data_file(task.file)
                for file in merged:
                    update.append_data_file(file)
        return len(tasks) - len(merged)

    @staticmethod
    def _small_groups(tbl: Any) -> list[list[Any]]:
        """Small data files, by partition, in lots that fit in memory and are worth a commit.

        A file with delete files beside it is left to the engine that wrote them."""
        partitions: dict[tuple[int, str], list[Any]] = {}
        for task in tbl.scan().plan_files():
            if task.file.file_size_in_bytes < _SMALL_FILE and not task.delete_files:
                partitions.setdefault((task.file.spec_id, repr(task.file.partition)), []).append(task)
        groups = []
        for tasks in partitions.values():
            group: list[Any] = []
            size = 0
            for task in tasks:
                if size >= _MERGED_FILE:
                    groups.append(group)
                    group, size = [], 0
                group.append(task)
                size += task.file.file_size_in_bytes
            groups.append(group)
        return [g for g in groups if len(g) >= _WORTH_MERGING]

    def expire_snapshots(
        self, table: str, *, before: datetime, recorded: Mapping[str, Collection[str]]
    ) -> int:
        tbl = self._load(table)
        old, _ = self._expirable(tbl, before, recorded)
        if not old:
            return 0
        try:
            tbl.maintenance.expire_snapshots().by_ids(old).commit()
        except Exception as e:
            raise CatalogError(
                f"could not expire snapshots of '{table}' in catalog '{self.name}': {e}"
            ) from e
        return len(old)

    @staticmethod
    def _expirable(
        tbl: Any, before: datetime, recorded: Mapping[str, Collection[str]]
    ) -> tuple[list[int], int]:
        """The ids to drop, and how many old snapshots are staying for the record they hold."""
        heads = {ref.snapshot_id for ref in tbl.metadata.refs.values()}
        cutoff = before.timestamp() * 1000
        old, kept = [], 0
        for snapshot in tbl.metadata.snapshots:
            if snapshot.timestamp_ms >= cutoff or snapshot.snapshot_id in heads:
                continue
            stamps = snapshot.summary.additional_properties if snapshot.summary else {}
            if any(key in stamps and stamps[key] not in ids for key, ids in recorded.items()):
                kept += 1
            else:
                old.append(snapshot.snapshot_id)
        return old, kept

    def unused_files(self, table: str, *, before: datetime, delete: bool = False) -> Unused:
        """What lies in the table's `data` and `metadata` folders, less everything the table needs.

        Listing finds what following the expired snapshots would not: files left by a write that
        failed, and by every expiry before this existed.

        Three things keep a needed file safe. A file newer than `before` may belong to a write that
        has not committed yet. What a recent version of the table needed may still be being read
        (`_recent_versions`). And the listing has to contain everything the table needs from those
        folders: when it does not, the two are not naming files the same way, and nothing is deleted."""
        tbl = self._load(table)
        try:
            return self._unused(tbl, before, delete)
        except CatalogError:
            raise
        except Exception as e:
            raise CatalogError(
                f"could not clear unused files of '{table}' in catalog '{self.name}': {e}"
            ) from e

    def _unused(self, tbl: Any, before: datetime, delete: bool) -> Unused:
        from pyarrow.fs import FileSelector, FileType
        from pyiceberg.io.pyarrow import PyArrowFileIO

        if str(tbl.properties.get("gc.enabled", "true")).lower() == "false":
            return Unused(kept="the table sets gc.enabled to false")
        if not isinstance(tbl.io, PyArrowFileIO):
            return Unused(kept=f"files cannot be listed through {type(tbl.io).__name__}")

        def path(location: str) -> str:
            return tbl.io.parse_location(location, tbl.io.properties)[2]

        versions = self._recent_versions(tbl)
        if versions is None:
            return Unused(kept="it changes too often to know what is still being read")
        needed = {path(f) for f in self._needed(tbl.io, versions)}

        scheme, netloc, root = tbl.io.parse_location(tbl.location(), tbl.io.properties)
        fs = tbl.io.fs_by_scheme(scheme, netloc)
        folders = [f"{root.rstrip('/')}/{name}/" for name in ("data", "metadata")]
        listed = {
            info.path: info
            for folder in folders
            for info in fs.get_file_info(FileSelector(folder, recursive=True, allow_not_found=True))
            if info.type == FileType.File
        }
        missing = [f for f in needed if f.startswith(tuple(folders)) and f not in listed]
        if missing or path(tbl.metadata_location) not in listed:
            return Unused(kept="its files are not all where the table says they are")

        # Read again now that the listing is done, in case a commit since then took up an old file.
        latest = self._recent_versions(tbl.refresh())
        if latest is None:
            return Unused(kept="it changes too often to know what is still being read")
        needed |= {path(f) for f in self._needed(tbl.io, latest)}

        unused = [
            info
            for name, info in listed.items()
            if name not in needed and name.endswith(_WRITTEN_BY_ICEBERG) and info.mtime < before
        ]
        if delete:
            for info in unused:
                fs.delete_file(info.path)
        return Unused(files=len(unused), size=sum(info.size for info in unused))

    @staticmethod
    def _recent_versions(tbl: Any) -> list[tuple[str, Any]] | None:
        """The table's metadata now, and each earlier version a read under way may have started from.

        None when the table no longer lists them all, because it changed more often in that time than
        it keeps versions."""
        from pyiceberg.serializers import FromInputFile

        since = (time.time() - _STILL_READING) * 1000
        log = tbl.metadata.metadata_log
        versions = [(tbl.metadata_location, tbl.metadata)]
        superseded = tbl.metadata.last_updated_ms
        for entry in reversed(log):
            if superseded < since:
                return versions
            file = tbl.io.new_input(entry.metadata_file)
            versions.append((entry.metadata_file, FromInputFile.table_metadata(file)))
            superseded = entry.timestamp_ms
        most = int(tbl.properties.get("write.metadata.previous-versions-max", 100))
        return None if superseded >= since and len(log) >= most else versions

    @staticmethod
    def _needed(io: Any, versions: list[tuple[str, Any]]) -> set[str]:
        """Every file these versions of a table refer to, from their own metadata down to the data."""
        needed: set[str] = set()
        lists, manifests = {}, {}
        for location, meta in versions:
            needed.add(location)
            needed.update(entry.metadata_file for entry in meta.metadata_log)
            needed.update(s.statistics_path for s in (*meta.statistics, *meta.partition_statistics))
            lists.update({s.manifest_list: s for s in meta.snapshots})
        for name, snapshot in lists.items():
            needed.add(name)
            manifests.update({m.manifest_path: m for m in snapshot.manifests(io)})
        for name, manifest in manifests.items():
            needed.add(name)
            needed.update(e.data_file.file_path for e in manifest.fetch_manifest_entry(io))
        return needed

    # --- shared by both log ports --------------------------------------------------------

    def _ensure_meta_table(self, table: str, columns: Sequence[Column]) -> None:
        if self.table_exists(table):
            return
        self.ensure_namespace(table)
        self.create_table(table, columns, properties={"loom.managed": "true"})

    def _append_meta_row(
        self, table: str, columns: Sequence[Column], row: Mapping[str, Any], doing: str
    ) -> None:
        self._ensure_meta_table(table, columns)
        tbl = self._load(table)
        self._gather_manifests(tbl)
        try:
            tbl.append(self._batch(tbl, [row]))
        except Exception as e:
            raise CatalogError(
                f"could not {doing} '{table}' in catalog '{self.name}': {e}"
            ) from e

    @staticmethod
    def _key_filter(key_column: str, key_value: Any):
        """`IsNull` rather than `EqualTo` for None, for the same reason `_row_filter` does it: an
        Iceberg equality against null never matches, so a null key would delete nothing and the
        append beside it would then duplicate the row instead of replacing it."""
        from pyiceberg.expressions import EqualTo, IsNull

        return IsNull(key_column) if key_value is None else EqualTo(key_column, key_value)


def _version(snapshot: Any) -> Version:
    summary = snapshot.summary.additional_properties if snapshot.summary else {}
    return Version(
        snapshot_id=snapshot.snapshot_id,
        at=datetime.fromtimestamp(snapshot.timestamp_ms / 1000, UTC),
        stamps={k: v for k, v in summary.items() if k.startswith("loom.")},
    )


def build(name: str, ctype: str, uri: str, warehouse: str | None, properties: Mapping[str, object]):
    """Construct a pyiceberg catalog for a `CatalogConfig`. Called only by the factory."""
    props: dict[str, str] = {str(k): str(v) for k, v in properties.items()}
    props["uri"] = uri
    if warehouse:
        props["warehouse"] = warehouse

    try:
        if ctype == "iceberg-sql":
            from pyiceberg.catalog.sql import SqlCatalog

            impl: Any = SqlCatalog(name, **props)
        elif ctype == "iceberg-rest":
            from pyiceberg.catalog.rest import RestCatalog

            impl = RestCatalog(name, **props)
        else:  # pragma: no cover - config validation rejects unknown types first
            raise CatalogError(f"unsupported catalog type '{ctype}'")
    except ImportError as e:
        raise CatalogError(
            f"catalog '{name}' needs pyiceberg — install the extra: pip install 'loom-ontology[iceberg]' ({e})"
        ) from e
    except CatalogError:
        raise
    except Exception as e:
        raise CatalogError(f"could not open catalog '{name}' ({ctype}): {e}{_local_hint(ctype, uri)}") from e

    return PyIcebergCatalog(name=name, _impl=impl)


def _local_hint(ctype: str, uri: str) -> str:
    """Turn SQLite's "unable to open database file" into something actionable.

    A local `iceberg-sql` catalog is the first thing anyone runs, and the underlying error names
    neither the path nor the reason — an absent warehouse directory looks identical to a permissions
    problem. Loom won't create the directory itself (a warehouse is the user's data, not ours), so
    the least it can do is say which one is missing."""
    prefix = "sqlite:///"
    if ctype != "iceberg-sql" or not uri.startswith(prefix):
        return ""
    parent = Path(uri[len(prefix):]).parent
    if parent.parts and not parent.is_dir():
        return f"\n  hint: the warehouse directory '{parent}' does not exist — create it, or run your seed step first"
    return ""
