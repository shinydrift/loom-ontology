"""The two questions an agent has about a long text: where is the answer, and what does it say there.

Both go through the `Resolver`, so both see the rows the caller may see and nothing else. Searching
takes two steps, because a document is what the engine can rank and a passage is what an agent can
read: the engine picks the documents with most to say about the words, and their passages are then
ranked against each other by the same formula and the same word weights.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .splitter import Passage, split
from .words import rarity, scores, terms

if TYPE_CHECKING:
    from ..resolver import Resolver

CANDIDATES = 50
"""How many documents have their passages ranked. A document outside the best fifty would have to
hold the best passage while barely mentioning the words overall."""

DEFAULT_PASSAGES = 10
MAX_PASSAGES = 50


@dataclass(frozen=True)
class Hit:
    """A passage that ranked, and which document it is from."""

    key: Any
    title: Any
    passage: Passage
    of: int
    """How many passages the document has."""


@dataclass(frozen=True)
class PassageSearch:
    object_type: str
    property: str
    hits: tuple[Hit, ...]
    """Best first."""


@dataclass(frozen=True)
class Document:
    """One document read in order, from `offset`."""

    title: Any
    total: int
    passages: tuple[Passage, ...]


def search_passages(
    resolver: Resolver,
    object_type: str,
    text: str,
    filters: Mapping[str, Any] | None = None,
    limit: int | None = None,
) -> PassageSearch:
    """The passages of this type's documents that have most to do with `text`."""
    from ..resolver import ResolverError

    obj, prop = resolver.passages_of(object_type)
    wanted = passage_limit(limit)
    looked_for = terms(text)
    if not looked_for:
        raise ResolverError(
            f"there is nothing to search '{object_type}' for — 'text' holds no letters or digits"
        )
    found = resolver.rank_by_words(object_type, looked_for, filters, limit=CANDIDATES)
    weights = {
        word: rarity(found.documents, holding)
        for word, holding in zip(looked_for, found.holding, strict=True)
    }

    hits: list[Hit] = []
    for row in found.rows:
        title = row.get(obj.title)
        passages = split(row[prop.name])
        hits += [Hit(row[obj.primary_key], title, p, len(passages)) for p in passages]
    ranked = scores([context(h.title, h.passage) for h in hits], weights)
    # `sorted` is stable, so equal passages stay in the order of their documents, and then in the
    # order of the text: the same search gives the same answer.
    order = sorted((i for i, s in enumerate(ranked) if s > 0), key=lambda i: -ranked[i])
    return PassageSearch(object_type, prop.name, tuple(hits[i] for i in order[:wanted]))


def read_passages(
    resolver: Resolver, object_type: str, key: Any, limit: int | None = None, offset: int = 0
) -> Document | None:
    """One document's passages in the order they are written, or None if there is no such document."""
    from ..resolver import ResolverError

    obj, prop = resolver.passages_of(object_type)
    wanted = passage_limit(limit)
    if offset < 0:
        raise ResolverError(f"offset must be >= 0, got {offset}")
    row = resolver.get(object_type, key)
    if row is None:
        return None
    passages = split(row.get(prop.name) or "")
    return Document(row.get(obj.title), len(passages), passages[offset : offset + wanted])


def context(title: Any, passage: Passage) -> str:
    """What a passage is ranked by: itself, and what it is under."""
    return "\n".join(str(part) for part in (title, passage.heading, passage.text) if part)


def passage_limit(limit: int | None) -> int:
    """Refused rather than clamped, for the reason `Resolver._page_size` gives."""
    from ..resolver import ResolverError

    if limit is None:
        return DEFAULT_PASSAGES
    if not 1 <= limit <= MAX_PASSAGES:
        raise ResolverError(f"limit must be from 1 to {MAX_PASSAGES}, got {limit}")
    return limit
