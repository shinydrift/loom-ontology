"""`loom compact` — which tables to tidy, and in what order.

Loom changes one row per commit, so a busy table collects small files and snapshots, and so does the
edit log beside it. The catalog port does the work; this decides where to point it: every table the
ontology is backed by, and every table Loom made for itself, in each catalog.

Not on the MCP surface. It changes no row, but it rewrites files and can shorten history, and when to
do that is an operator's decision."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .catalog.base import (
    EDIT_LOG_TABLE,
    LOAD_LOG_TABLE,
    SEQUENCE_LOG_TABLE,
    Catalog,
    Unused,
    Upkeep,
    upkeep_writer_for,
    vector_table,
)
from .embed.passages import passage_vector_table
from .migrate.meta import META_TABLE
from .model import Ontology

STAMPS = {"loom.edit_id": (EDIT_LOG_TABLE, "edit_id"), "loom.load_id": (LOAD_LOG_TABLE, "load_id")}
"""What Loom stamps into its commits, and where the matching record should be."""


@dataclass(frozen=True)
class TableUpkeep:
    catalog: str
    table: str
    found: Upkeep
    unused: Unused | None = None
    """None when nobody asked: finding out means listing the table's folders."""

    @property
    def pending(self) -> bool:
        unused = self.unused is not None and self.unused.files
        return bool(self.found.small_files or self.found.expirable or unused)

    def describe(self) -> str:
        f = self.found
        line = f"{self.catalog}.{self.table}: {f.files} file(s), {f.small_files} to merge"
        line += f" · {f.snapshots} snapshot(s), {f.expirable} to expire"
        if f.kept:
            line += f", {f.kept} old one(s) kept: each is the only record of a write that was never logged"
        if self.unused is not None:
            line += f" · {self.unused.files} unused file(s), {self.unused.size / 10**6:.1f} MB"
            if self.unused.kept:
                line += f": none looked for, {self.unused.kept}"
        return line

    def as_json(self) -> dict[str, Any]:
        f = self.found
        out = {
            "catalog": self.catalog, "table": self.table, "files": f.files, "smallFiles": f.small_files,
            "snapshots": f.snapshots, "expirable": f.expirable, "kept": f.kept,
        }
        if self.unused is not None:
            out |= {"unusedFiles": self.unused.files, "unusedBytes": self.unused.size}
        return out


@dataclass
class Compactor:
    ontology: Ontology
    catalogs: Mapping[str, Catalog]

    def tables(self) -> list[tuple[str, str]]:
        """Every table that exists, once each, the ontology's own before Loom's."""
        named = [(o.backing_catalog, o.backing_table) for o in self.ontology.object_types.values()]
        links = [link.through for link in self.ontology.link_types.values() if link.through]
        named += [(t.catalog, t.table) for t in links]
        for obj in self.ontology.object_types.values():
            named.append((obj.backing_catalog, vector_table(obj.api_name)))
            named.append((obj.backing_catalog, passage_vector_table(obj.api_name)))
        for catalog in sorted({c for c, _ in named}):
            named += [(catalog, t) for t in (EDIT_LOG_TABLE, LOAD_LOG_TABLE, SEQUENCE_LOG_TABLE, META_TABLE)]
        return [(c, t) for c, t in dict.fromkeys(named) if self.catalogs[c].table_exists(t)]

    def plan(self, before: datetime | None = None, delete_unused: bool = False) -> list[TableUpkeep]:
        recorded = {c: self._recorded(c) for c in {c for c, _ in self.tables()}} if before else {}
        plan = []
        for c, t in self.tables():
            writer = upkeep_writer_for(self.catalogs[c])
            found = writer.upkeep(t, before=before, recorded=recorded.get(c, {}))
            unused = writer.unused_files(t, before=before) if before and delete_unused else None
            plan.append(TableUpkeep(c, t, found, unused))
        return plan

    def tidy(
        self, item: TableUpkeep, before: datetime | None = None, delete_unused: bool = False
    ) -> dict[str, Any]:
        """Merge first: it is the part that always helps, and a failure further on should not cost it.

        Deleting comes last and still finds only what earlier runs let go of: what this one just
        merged or expired may be being read."""
        writer = upkeep_writer_for(self.catalogs[item.catalog])
        merged = writer.merge_small_files(
            item.table, commit_properties={"loom.compact_id": uuid.uuid4().hex}
        )
        expired = 0
        if before is not None:
            expired = writer.expire_snapshots(
                item.table, before=before, recorded=self._recorded(item.catalog)
            )
        done = {
            "catalog": item.catalog, "table": item.table,
            "filesMerged": merged, "snapshotsExpired": expired,
        }
        if before is not None and delete_unused:
            gone = writer.unused_files(item.table, before=before, delete=True)
            done |= {"filesDeleted": gone.files, "bytesDeleted": gone.size}
        return done

    def _recorded(self, catalog: str) -> dict[str, frozenset[str]]:
        """The ids each log holds. A log that does not exist holds none, so every stamp is kept."""
        out = {}
        for stamp, (table, column) in STAMPS.items():
            rows = []
            if self.catalogs[catalog].table_exists(table):
                rows = self.catalogs[catalog].scan(table, columns=[column]).to_pylist()
            out[stamp] = frozenset(r[column] for r in rows)
        return out


def build_compactor(ontology: Ontology, catalogs: Mapping[str, Catalog]) -> Compactor:
    return Compactor(ontology=ontology, catalogs=catalogs)
