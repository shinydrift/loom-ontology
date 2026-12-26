"""The search evaluation in `evals/search`, minus the model.

What a real model scores is not something CI can assert, so this holds the two things that would make
a score meaningless: a question whose labelled answer is no longer in the documentation, and a runner
that no longer drives the served tools. The model here is a bag of hashed words, so a run is free,
offline and the same every time."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import zlib
from pathlib import Path

import pytest

pytest.importorskip("pyiceberg", reason="needs the [iceberg] extra")
pytest.importorskip("duckdb", reason="needs the [duckdb] extra")

RUN = Path(__file__).resolve().parents[1] / "evals" / "search" / "run.py"


@pytest.fixture(scope="module")
def run():
    spec = importlib.util.spec_from_file_location("search_eval", RUN)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the class is built
    spec.loader.exec_module(module)
    yield module
    del sys.modules[spec.name]


class HashedWords:
    model = "hashed-words"
    dims = 256

    def embed(self, texts):
        return [self._one(t) for t in texts]

    def _one(self, text):
        vector = [0.0] * self.dims
        for word in re.findall(r"\w+", text.lower()):
            vector[zlib.crc32(word.encode()) % self.dims] += 1.0
        return vector


def test_every_labelled_answer_is_still_in_the_documentation(run):
    docs = {path: run.squash(text) for path, text in run.documents().items()}
    missing = [
        f"{q.text} -> {doc}: {quote}"
        for q in run.questions()
        for doc, quote in q.answers
        if run.squash(quote) not in docs.get(doc, "")
    ]
    assert missing == [], "an edit moved an answer: update evals/search/questions.yaml"


def test_the_questions_are_distinct_and_of_both_kinds(run):
    asked = run.questions()
    assert len({q.text for q in asked}) == len(asked) >= 60
    assert min(sum(q.kind == kind for q in asked) for kind in ("words", "meaning")) >= 25


def test_the_runner_scores_the_served_tools(run, tmp_path):
    served = run.warehouse(tmp_path, "hashed-words", provider=HashedWords())
    page = json.loads(served.embedded.call("search_document_passages", {"text": "policy"})[0])
    assert page["searchedBy"] == ["words", "meaning"]
    asked = run.questions()
    for search in run.methods(served).values():
        numbers = run.score(search, asked)
        assert all(0 <= v <= 1 for k, v in numbers.items() if not k.startswith("chars"))
        # Far from a claim about quality: even a bag of words beats finding nothing.
        assert numbers["doc@5"] > 0.2 and numbers["chars@5"] > 0


def test_a_perfect_and_an_empty_search_score_as_such(run):
    asked = run.questions()
    answers = {q.text: q.answers[0] for q in asked}
    perfect = run.score(lambda text: [run.Found(*answers[text])], asked)
    assert {v for k, v in perfect.items() if not k.startswith("chars")} == {1.0}
    assert set(run.score(lambda text: [], asked).values()) == {0.0}
