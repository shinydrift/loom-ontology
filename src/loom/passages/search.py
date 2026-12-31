"""The two questions an agent has about a long text: where is the answer, and what does it say there.

Both go through the `Resolver`, so both see the rows the caller may see and nothing else. Searching
takes two steps, because a document is what the engine can rank and a passage is what an agent can
read: the engine picks the documents with most to say about the words, and their passages are then
ranked against each other by the same formula and the same word weights.

Where a deployment has embedded the passages, they are ranked a second time by meaning, and the two
orders are merged by position alone (reciprocal rank fusion). A BM25 score and a cosine similarity
are not on one scale, and a place in a list is something both have.

Last, no document may fill the page: see `spread`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..embed.store import source_hash
from .splitter import Passage, split
from .words import rarity, scores, terms

if TYPE_CHECKING:
    from ..embed.match import Matcher
    from ..resolver import Resolver

CANDIDATES = 50
"""How many documents have their passages ranked. A document outside the best fifty would have to
hold the best passage while barely mentioning the words overall."""

RANKED = 100
"""How far down each order counts towards the merged one."""

FUSION_K = 60
"""How little the very top of an order counts over the rest of it. 60 is the published constant."""

WORDS_COUNT = 2
"""How much a place in the order by words counts, against 1 in the order by meaning. The small local
model finds the right document less often than the words do, so an equal say pushed right answers down."""

PER_DOCUMENT = 2
"""How many passages of one document come before the rest of what was found. A question that needs
several documents wants few, and a sentence that is not in its document's best passage wants more: on
600 such questions, one per document found the most documents and lost the sentence more often."""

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
    searched_by: tuple[str, ...] = ("words",)
    """`words`, and `meaning` too where the passages have been embedded."""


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
    matcher: Matcher | None = None,
) -> PassageSearch:
    """The passages of this type's documents that have most to do with `text`.

    `matcher` is this deployment's ability to rank by meaning. Without one, or before anything has
    been embedded, the words decide alone and `searched_by` says so."""
    from ..resolver import ResolverError

    obj, prop = resolver.passages_of(object_type)
    wanted = passage_limit(limit)
    looked_for = terms(text)
    if not looked_for:
        raise ResolverError(
            f"there is nothing to search '{object_type}' for — 'text' holds no letters or digits"
        )
    by_words = _by_words(resolver, object_type, looked_for, filters)
    nearest = matcher.nearest_passages(resolver, object_type, text, filters, RANKED) if matcher else None
    if nearest is None:
        return PassageSearch(object_type, prop.name, tuple(spread(by_words)[:wanted]))

    texts = resolver.texts_of(object_type, tuple(dict.fromkeys(key for key, _ in nearest.ranked)))
    stored_as: dict[tuple[Any, str], Hit] = {}
    for hit in _passages_in(resolver, object_type, texts):
        digest = source_hash(hit.passage.text, nearest.model, nearest.dims, prop.name)
        stored_as.setdefault((hit.key, digest), hit)
    # A vector whose passage has been edited or removed since matches nothing here, and is dropped.
    by_meaning = [stored_as[found] for found in nearest.ranked if found in stored_as]
    merged = spread(fuse(by_words[:RANKED], by_meaning))
    return PassageSearch(object_type, prop.name, tuple(merged[:wanted]), ("words", "meaning"))


def _by_words(
    resolver: Resolver, object_type: str, looked_for: Sequence[str], filters: Mapping[str, Any] | None
) -> list[Hit]:
    found = resolver.rank_by_words(object_type, looked_for, filters, limit=CANDIDATES)
    weights = {
        word: rarity(found.documents, holding)
        for word, holding in zip(looked_for, found.holding, strict=True)
    }
    hits = _passages_in(resolver, object_type, found.rows)
    ranked = scores([context(h.title, h.passage) for h in hits], weights)
    # `sorted` is stable, so equal passages stay in the order of their documents, and then in the
    # order of the text: the same search gives the same answer.
    order = sorted((i for i, s in enumerate(ranked) if s > 0), key=lambda i: -ranked[i])
    return [hits[i] for i in order]


def _passages_in(resolver: Resolver, object_type: str, rows: Iterable[Mapping[str, Any]]) -> list[Hit]:
    obj, prop = resolver.passages_of(object_type)
    hits: list[Hit] = []
    for row in rows:
        passages = split(row[prop.name])
        hits += [Hit(row[obj.primary_key], row.get(obj.title), p, len(passages)) for p in passages]
    return hits


def fuse(by_words: Sequence[Hit], by_meaning: Sequence[Hit]) -> list[Hit]:
    """One order from two, by reciprocal rank: high in both beats first in either."""
    score: dict[tuple[Any, int], float] = {}
    hits: dict[tuple[Any, int], Hit] = {}
    for order, counts in ((by_words, WORDS_COUNT), (by_meaning, 1)):
        for place, hit in enumerate(order, start=1):
            which = (hit.key, hit.passage.position)
            hits.setdefault(which, hit)
            score[which] = score.get(which, 0.0) + counts / (FUSION_K + place)
    return [hits[which] for which in sorted(score, key=lambda w: -score[w])]


def spread(hits: Iterable[Hit]) -> list[Hit]:
    """The best `PER_DOCUMENT` passages of every document, then the others. Both keep their order.

    The others are kept, so a page is still full where few documents match."""
    shown: Counter[Any] = Counter()
    first, others = [], []
    for hit in hits:
        shown[hit.key] += 1
        (first if shown[hit.key] <= PER_DOCUMENT else others).append(hit)
    return first + others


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
    """What a passage is ranked by when ranking by words: itself, and what it is under."""
    return "\n".join(str(part) for part in (title, passage.heading, passage.text) if part)


def passage_limit(limit: int | None) -> int:
    """Refused rather than clamped, for the reason `Resolver._page_size` gives."""
    from ..resolver import ResolverError

    if limit is None:
        return DEFAULT_PASSAGES
    if not 1 <= limit <= MAX_PASSAGES:
        raise ResolverError(f"limit must be from 1 to {MAX_PASSAGES}, got {limit}")
    return limit
