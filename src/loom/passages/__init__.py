"""Searching and reading whole documents a passage at a time.

`split` says what the passages of a text are, `words` how much one has to do with a query, and
`search` puts them together over an ontology. Nothing here is stored: passages are worked out from
the text as it is when it is read, so there is nothing to keep up to date.
"""

from .search import Document, Hit, PassageSearch, read_passages, search_passages
from .splitter import Passage, split

__all__ = [
    "Document",
    "Hit",
    "Passage",
    "PassageSearch",
    "read_passages",
    "search_passages",
    "split",
]
