"""Which words a text is made of, and how much a passage has to do with the ones asked for.

BM25, the usual formula for ranking by words: a word counts for more the fewer documents hold it, a
repeated word counts for less each time, and a long text needs more of it than a short one to score
the same. Two halves share it. The engine counts words over whole documents, where the data is; this
module scores the passages of the few documents that came out on top. `WORD` is what both mean by a
word, so what one half finds the other can too.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence

K1 = 1.2
B = 0.75

WORD = re.compile(r"[^\W_]+")
"""A run of letters and digits. An underscore separates, so `edit id` finds `edit_id`.

No stemming: `export` does not find `exports`. And a language written without spaces is one long word
to this, so it is not searchable by word."""

MAX_TERMS = 32
"""Each is counted across every document, so a pasted page is cut to its first few words."""

_COMMON = frozenset(
    "a an and are as at be by can do does for from has have how i if in into is it its me my of on or "
    "our so than that the their them then there these they this to was we were what when where which "
    "who why will with would you your".split()
)
"""English words that say nothing about a topic. Skipping them is mostly about speed, since BM25 would
give them almost no weight anyway."""


def words(text: str) -> list[str]:
    return WORD.findall(text.lower())


def terms(query: str) -> tuple[str, ...]:
    """The distinct words of a query worth looking for, in the order asked.

    The common words come back if they are all there is, so a search for "The Who" still searches."""
    found = list(dict.fromkeys(words(query)))
    return tuple([w for w in found if w not in _COMMON] or found)[:MAX_TERMS]


def rarity(documents: int, holding: int) -> float:
    """How much one word tells you, given how many of the documents hold it. Never negative."""
    return math.log(1 + (documents - holding + 0.5) / (holding + 0.5))


def scores(texts: Sequence[str], weights: Mapping[str, float]) -> list[float]:
    """How well each text answers for the weighted words. 0 for a text that holds none of them."""
    counted = [Counter(words(t)) for t in texts]
    lengths = [sum(c.values()) for c in counted]
    average = (sum(lengths) / len(lengths) if lengths else 0) or 1
    out = []
    for counts, length in zip(counted, lengths, strict=True):
        damping = K1 * (1 - B + B * length / average)
        out.append(
            sum(
                weight * counts[word] * (K1 + 1) / (counts[word] + damping)
                for word, weight in weights.items()
                if counts[word]
            )
        )
    return out
