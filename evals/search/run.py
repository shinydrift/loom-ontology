"""How well Loom's search finds the passage that answers a question.

    python evals/search/run.py                       # the local model named below
    python evals/search/run.py --model <name>        # another model fastembed can run

It loads this repository's own documentation into a temporary warehouse, one row per file, asks the
questions in `questions.yaml` through the served tools, and prints one line per way of searching.
**Only local models**: there is no option for a hosted one, so a run never costs anything. The first
run downloads the model.

Three numbers, because "found it" means three things to an agent:

- **doc@k** — the right document is among the first k *documents*.
- **answer@k** — the sentence that answers the question is in the text of the first k *results*.
- **chars@k** — how much text an agent has to read to get those k results. A method that returns whole
  documents scores well on `answer@k` for a reason that is no use to anyone, and this is what shows it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import textwrap
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import yaml

HERE = Path(__file__).resolve().parent
DOCS = HERE.parents[1] / "docs"
QUESTIONS = HERE / "questions.yaml"
RESULTS = 10

SPEC = """
objectType:
  apiName: Document
  primaryKey: path
  title: title
  backing: { catalog: local, table: docs.documents }
  properties:
    - { name: path, type: string, column: path, unique: true }
    - { name: title, type: string, column: title }
    - { name: body, type: string, column: body }
  searchable: [path, title]
  semantic: body
  passages: body
"""

CONFIG = """
version: 0
catalogs:
  local: {{ type: iceberg-sql, uri: "sqlite:///{root}/catalog.db", warehouse: "file://{root}/warehouse" }}
engine: {{ type: duckdb }}
mcp:
  name: docs
  embedding: {{ provider: local, model: "{model}" }}
governance: {{ ingest: allowed }}
ingest:
  - {{ name: documents, objectType: Document, mode: append, format: ndjson }}
"""


@dataclass(frozen=True)
class Question:
    text: str
    kind: str
    answers: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Found:
    """One search result: which document, and the text an agent is handed."""

    doc: str
    text: str


Search = Callable[[str], Sequence[Found]]


class Served(NamedTuple):
    """The documentation, served twice over one warehouse."""

    embedded: Any
    words_only: Any
    """As a deployment with no embedding model serves it."""


def squash(text: str) -> str:
    """Line breaks in Markdown are layout, so a quote may run across them."""
    return re.sub(r"\s+", " ", text)


def questions() -> list[Question]:
    return [
        Question(q["question"], q["kind"], tuple((a["doc"], a["quote"]) for a in q["answers"]))
        for q in yaml.safe_load(QUESTIONS.read_text())
    ]


def documents() -> dict[str, str]:
    return {p.relative_to(DOCS).as_posix(): p.read_text() for p in sorted(DOCS.rglob("*.md"))}


def warehouse(root: Path, model: str, provider: Any = None):
    """The documentation as a served, embedded deployment. `provider` stands in for the model."""
    from loom import build
    from loom.catalog import open_catalogs
    from loom.cli import main
    from loom.config import find_config, load_config
    from loom.embed import build_embedder
    from loom.embed.match import bind_matching
    from loom.errors import Diagnostics
    from loom.mcp.server import LoomMCPServer
    from loom.resolver import build_resolver

    ontology_dir = root / "ontology"
    ontology_dir.mkdir()
    (root / "warehouse").mkdir()
    (ontology_dir / "document.yaml").write_text(textwrap.dedent(SPEC))
    (root / "loom.yaml").write_text(textwrap.dedent(CONFIG.format(root=root.as_posix(), model=model)))
    with (root / "documents.ndjson").open("w") as out:
        for path, body in documents().items():
            title = next((line.lstrip("# ") for line in body.splitlines() if line.startswith("# ")), path)
            out.write(json.dumps({"path": path, "title": title, "body": body}) + "\n")
    for command in (
        ["apply", str(ontology_dir), "--yes"],
        ["ingest", "documents", str(root / "documents.ndjson"), str(ontology_dir), "--yes"],
    ):
        if main(command):
            raise SystemExit(f"loom {command[0]} failed")

    diag = Diagnostics()
    config = load_config(find_config(ontology_dir), diag)
    ontology, _ = build(ontology_dir)
    diag.raise_if_errors()
    catalogs = open_catalogs(config)

    embedder = build_embedder(ontology, config, catalogs)
    if provider is not None:
        embedder.provider = provider
    result = embedder.reconcile()
    if not result.ok:
        raise SystemExit("; ".join(f.message for f in result.failures))

    from dataclasses import replace

    # The same provider object, so the model is loaded once.
    matcher = replace(bind_matching(ontology, config, catalogs), provider=embedder.provider)
    resolver = build_resolver(ontology, config, catalogs)
    return Served(
        LoomMCPServer.from_resolver(resolver, matcher=matcher), LoomMCPServer.from_resolver(resolver)
    )


def methods(served: Served) -> dict[str, Search]:
    """Every way of searching to compare. A new one is a new entry here."""

    def call(server, tool: str, arguments: dict) -> dict:
        text, is_error = server.call(tool, arguments)
        if is_error:
            raise SystemExit(f"{tool}: {text}")
        return json.loads(text)

    def match(question: str) -> list[Found]:
        page = call(served.embedded, "match_document", {"text": question, "limit": RESULTS})
        return [Found(m["object"]["path"], m["object"]["body"]) for m in page["matches"]]

    def passages(server) -> Search:
        def search(question: str) -> list[Found]:
            page = call(server, "search_document_passages", {"text": question, "limit": RESULTS})
            return [Found(p["key"], p["text"]) for p in page["passages"]]

        return search

    return {
        "match_ (one vector per document)": match,
        "search_ passages (words)": passages(served.words_only),
        "search_ passages (words, meaning)": passages(served.embedded),
    }


def score(search: Search, asked: Sequence[Question]) -> dict[str, float]:
    """The averages over `asked`, each between 0 and 1 except `chars@5`."""
    totals = {"doc@1": 0.0, "doc@5": 0.0, "answer@5": 0.0, "answer@10": 0.0, "chars@5": 0.0}
    for q in asked:
        found = list(search(q.text))[:RESULTS]
        docs = list(dict.fromkeys(f.doc for f in found))
        right = {doc for doc, _ in q.answers}

        def answered(k: int, found=found, q=q) -> bool:
            return any(
                f.doc == doc and squash(quote) in squash(f.text)
                for f in found[:k]
                for doc, quote in q.answers
            )

        totals["doc@1"] += bool(right & set(docs[:1]))
        totals["doc@5"] += bool(right & set(docs[:5]))
        totals["answer@5"] += answered(5)
        totals["answer@10"] += answered(10)
        totals["chars@5"] += sum(len(f.text) for f in found[:5])
    return {name: total / len(asked) for name, total in totals.items()}


def report(served: Served) -> str:
    asked = questions()
    lines = []
    for kind in ("all", "words", "meaning"):
        chosen = [q for q in asked if kind in ("all", q.kind)]
        lines.append(f"\n{kind} ({len(chosen)} questions)")
        for name, search in methods(served).items():
            numbers = score(search, chosen)
            lines.append(
                f"  {name:<36}"
                + "  ".join(
                    f"{k} {v:,.0f}" if k.startswith("chars") else f"{k} {v:.2f}" for k, v in numbers.items()
                )
            )
    return "\n".join(lines)


def main_() -> int:
    parser = argparse.ArgumentParser(description="Measure Loom's search on its own documentation.")
    parser.add_argument("--model", default="BAAI/bge-small-en-v1.5", help="a local fastembed model")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        print(report(warehouse(Path(root), args.model)))
    return 0


if __name__ == "__main__":
    sys.exit(main_())
