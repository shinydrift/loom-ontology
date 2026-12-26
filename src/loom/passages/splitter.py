"""A long text as passages: pieces small enough to rank, and to hand to an agent whole.

**The passages of a text are its text, in order, with nothing added or lost.** Each is a slice, so
joining them gives back exactly what was split. That is what lets a passage be named by where it is
rather than stored anywhere: `split` is a pure function, so the same text always has the same
passages, and a document that changed has new ones the moment it is read.

Where a text is cut, in order of preference: at a Markdown heading, between paragraphs, between
sentences, between words, and only then in the middle of one. A heading always starts a new passage,
because what comes under it is about something else; the headings above a passage travel beside it as
`heading`, since "Limits" means little without "Exports" above it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

TARGET = 1200
"""About how many characters a passage may hold: a few paragraphs, so the answer and what makes sense
of it usually land together. Small embedding models read about 512 tokens, which this fits inside."""

_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_PARAGRAPH_END = re.compile(r"\n[ \t]*(?:\r?\n[ \t]*)+")
_BOUNDARIES = tuple(map(re.compile, (r"(?<=[.!?])[\"')\]]*\s+|(?<=[。！？])", r"\n", r"\s+")))
"""Inside a paragraph, best first: after a sentence, at the end of a line, between two words."""


@dataclass(frozen=True)
class Passage:
    position: int
    """0 for the first. Consecutive, so the passage after this one is `position + 1`."""
    heading: str
    """The headings it is under, outermost first: `Exports > Limits`. Empty for none."""
    start: int
    end: int
    text: str
    """What to show and to rank: the slice without the blank lines around it."""


def split(text: str, target: int = TARGET) -> tuple[Passage, ...]:
    """The passages of `text`, none for a text with nothing in it."""
    out: list[Passage] = []
    for heading, start, end in _sections(text):
        for a, b in _packed(text, start, end, target):
            shown = text[a:b].strip()
            if shown:
                out.append(Passage(len(out), heading, a, b, shown))
            elif out:
                # Blank space belongs to the passage before it, so that nothing is lost.
                last = out[-1]
                out[-1] = Passage(last.position, last.heading, last.start, b, last.text)
    if out and out[0].start:
        first = out[0]
        out[0] = Passage(first.position, first.heading, 0, first.end, first.text)
    return tuple(out)


def _sections(text: str) -> Iterator[tuple[str, int, int]]:
    """`(heading path, start, end)` for each stretch of text under one heading.

    Headings with nothing between them stay together, under the innermost: a title directly above
    its first section is not a passage anybody would want on its own."""
    path: list[tuple[int, str]] = []
    start = at = 0
    empty = True  # nothing but headings since `start`
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        mark = _FENCE.match(bare)
        if mark:
            # A `# comment` in a code block is not a heading. A fence closes on its own character,
            # at least as long as it opened.
            if fence is None:
                fence = mark[1]
            elif mark[1][0] == fence[0] and len(mark[1]) >= len(fence):
                fence = None
        heading = _HEADING.match(bare) if fence is None and not mark else None
        if heading:
            if not empty:
                yield _joined(path), start, at
                start = at
            level = len(heading[1])
            path = [p for p in path if p[0] < level] + [(level, heading[2])]
            empty = True
        elif bare.strip():
            empty = False
        at += len(line)
    if at > start:
        yield _joined(path), start, at


def _joined(path: list[tuple[int, str]]) -> str:
    return " > ".join(name for _, name in path if name)


def _packed(text: str, start: int, end: int, target: int) -> Iterator[tuple[int, int]]:
    """Paragraphs put together until the next would not fit; one too long for a passage is cut."""
    begin = at = start
    for stop in _paragraph_ends(text, start, end):
        # A scrap, usually a heading, is not worth a passage: it goes with what follows instead.
        if stop - begin > target and at - begin > target // 4:
            yield begin, at
            begin = at
        while stop - begin > target:
            cut = _cut(text, begin, begin + target)
            yield begin, cut
            begin = cut
        at = stop
    if end > begin:
        yield begin, end


def _paragraph_ends(text: str, start: int, end: int) -> Iterator[int]:
    for gap in _PARAGRAPH_END.finditer(text, start, end):
        yield gap.end()
    yield end


def _cut(text: str, begin: int, limit: int) -> int:
    """The last good place to cut at or before `limit`, never so early that it leaves a scrap."""
    floor = begin + (limit - begin) // 2
    for boundary in _BOUNDARIES:
        ends = [m.end() for m in boundary.finditer(text, floor, limit) if m.end() > floor]
        if ends:
            return ends[-1]
    return limit
