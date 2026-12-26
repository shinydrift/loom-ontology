"""The vectors of a document's passages, and how they are kept level with its text.

**A second sidecar beside the first, `_loom_meta.vectors__<type>__passages`, with one row per
passage.** Its `key` is the document's, so a document has as many rows as passages, and the port that
writes it needs nothing new: a merge replaces every row of the documents it names, and a delete
removes all of theirs. `__` cannot appear in an objectType's name, so no type's own sidecar can have
this name.

**It holds no text and no offsets, only a hash per vector.** A passage is worked out from its
document whenever it is needed, and `source_hash` is what says which vector belongs to it. So a
vector whose text is gone matches no passage and is simply not used, and editing one paragraph of a
long document leaves the hashes of the others as they were: only what changed is embedded again.

Only the passage's own text is embedded, not the title or the headings above it. It ranked better on
Loom's own evaluation, and it means that nothing a policy masks can shape a ranking.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..catalog.base import VECTOR_KEY_COLUMN, vector_table
from ..passages.splitter import split
from .provider import EmbeddingProvider
from .store import HASH_COLUMN, MODEL_COLUMN, VECTOR_COLUMN, VectorRow, VectorStore, now, oldest, source_hash

if TYPE_CHECKING:
    from ..catalog.base import Catalog, VectorWriter
    from ..model import ObjectType

BATCH_PASSAGES = 256
"""About how many passages to embed per commit. A document's passages are never split over two."""


def passage_store(obj: ObjectType, catalog: Catalog, writer: VectorWriter | None = None) -> VectorStore:
    """The sidecar of this type's passages. Without a writer it can only be read."""
    return VectorStore(
        catalog=catalog,
        object_type=passage_sidecar(obj.api_name),
        key_type=obj.pk_property.type.iceberg_type(),
        writer=writer,
    )


def passage_sidecar(object_type: str) -> str:
    """What the vector port is given in place of an object type's own name."""
    return f"{object_type}__passages"


def passage_vector_table(object_type: str) -> str:
    return vector_table(passage_sidecar(object_type))


@dataclass(frozen=True)
class PassageReconcile:
    """What one type's reconcile did, or would do. Counts passages, except where it says documents."""

    object_type: str
    table: str
    embedded_as_of: datetime | None = None
    """The oldest vector here before the run, as `TypeReconcile` reports it."""
    documents_read: int = 0
    documents_without_text: int = 0
    documents_unkeyed: int = 0
    documents_ambiguous: int = 0
    embedded: int = 0
    pruned: int = 0
    """Vectors removed because their text is gone, whether the document went or was edited."""
    current: int = 0

    def as_json(self) -> dict[str, Any]:
        return {
            "objectType": self.object_type,
            "table": self.table,
            "embeddedAsOf": self.embedded_as_of,
            "documentsRead": self.documents_read,
            "documentsWithoutText": self.documents_without_text,
            "documentsUnkeyed": self.documents_unkeyed,
            "documentsAmbiguous": self.documents_ambiguous,
            "passagesEmbedded": self.embedded,
            "passagesPruned": self.pruned,
            "passagesCurrent": self.current,
        }


@dataclass
class PassagePlan:
    """What separates a sidecar from the documents it describes."""

    wanted: Mapping[Any, Mapping[str, str]]
    """Document key -> passage hash -> the passage's text, for every document that has text."""
    stored: Mapping[Any, set[str]]
    embedded_as_of: datetime | None = None
    changed: list[Any] = field(default_factory=list)
    gone: list[Any] = field(default_factory=list)

    @property
    def to_embed(self) -> int:
        return sum(len(self.wanted[k].keys() - self.stored.get(k, set())) for k in self.changed)

    @property
    def to_prune(self) -> int:
        edited = sum(len(self.stored.get(k, set()) - self.wanted[k].keys()) for k in self.changed)
        return edited + self.pruned_documents

    @property
    def pruned_documents(self) -> int:
        return sum(len(self.stored[k]) for k in self.gone)

    @property
    def current(self) -> int:
        return sum(len(w) for w in self.wanted.values()) - self.to_embed


def stored_rows(store: VectorStore) -> list[dict[str, Any]]:
    """Every row without its vector: enough to decide what needs doing."""
    if not store.exists():
        return []
    columns = (VECTOR_KEY_COLUMN, HASH_COLUMN, MODEL_COLUMN, "embedded_at")
    return store.catalog.scan(store.table, columns=columns).to_pylist()


def plan(
    texts: Mapping[Any, str], stored: list[dict[str, Any]], model: str, dims: int, property_name: str
) -> PassagePlan:
    """Compare every document's passages with the vectors held for it."""
    wanted = {
        # A dict, so a passage repeated word for word in one document has one vector.
        key: {source_hash(p.text, model, dims, property_name): p.text for p in split(text)}
        for key, text in texts.items()
    }
    held: dict[Any, set[str]] = {}
    for row in stored:
        held.setdefault(row[VECTOR_KEY_COLUMN], set()).add(row[HASH_COLUMN])
    return PassagePlan(
        wanted=wanted,
        stored=held,
        embedded_as_of=oldest(r.get("embedded_at") for r in stored),
        changed=[k for k, hashes in wanted.items() if held.get(k, set()) != hashes.keys()],
        gone=[k for k in held if k not in wanted],
    )


def write(
    store: VectorStore, work: PassagePlan, provider: EmbeddingProvider, property_name: str
) -> Iterator[tuple[int, int]]:
    """Bring the changed documents level, yielding `(embedded, pruned)` after each commit.

    A document is replaced whole, in one commit, so a search never finds half of one. The vectors of
    passages that did not change are read back and written again rather than paid for again."""
    store.ensure()
    for batch in _batches(work):
        # Before the vectors to keep are read, so a document deleted while the model works makes the
        # commit refuse, rather than bringing its vectors back.
        expected = store.snapshot_id()
        kept = {k: _kept(store, k, work) for k in batch}
        new = [(k, h, t) for k in batch for h, t in work.wanted[k].items() if h not in kept[k]]
        vectors = provider.embed([text for _, _, text in new])
        stamped = now()
        rows = [row for held in kept.values() for row in held.values()]
        rows += [
            VectorRow(key, property_name, provider.model, len(vector), vector, digest, stamped)
            for (key, digest, _), vector in zip(new, vectors, strict=True)
        ]
        store.merge(rows, expect_snapshot_id=expected)
        yield len(new), sum(len(work.stored.get(k, set()) - work.wanted[k].keys()) for k in batch)


def _batches(work: PassagePlan) -> Iterator[list[Any]]:
    batch: list[Any] = []
    size = 0
    for key in work.changed:
        batch.append(key)
        size += len(work.wanted[key].keys() - work.stored.get(key, set()))
        if size >= BATCH_PASSAGES:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch


def _kept(store: VectorStore, key: Any, work: PassagePlan) -> dict[str, VectorRow]:
    """The stored rows of one document that still describe a passage it has."""
    if not work.stored.get(key, set()) & work.wanted[key].keys():
        return {}
    rows = store.catalog.scan(store.table, predicates=((VECTOR_KEY_COLUMN, key),)).to_pylist()
    return {
        # The hash covers the model and the width, so a match says those are current too.
        r[HASH_COLUMN]: VectorRow(
            key, r["property"], r[MODEL_COLUMN], r["dims"], r[VECTOR_COLUMN], r[HASH_COLUMN], r["embedded_at"]
        )
        for r in rows
        if r[VECTOR_KEY_COLUMN] == key and r[HASH_COLUMN] in work.wanted[key]
    }
