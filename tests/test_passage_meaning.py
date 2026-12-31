"""Passages by meaning: keeping their vectors level with the text, and searching with them.

The model is a table of synonyms, so a test can say what means the same without one word in common.
"""

import json
import re
import textwrap

import pytest

from loom import build
from loom.catalog.base import CatalogError, ConcurrencyError, vector_table
from loom.config import LoomConfig, McpConfig
from loom.embed import APPLIED, CONFLICT, FAILED, REFUSED, EmbedRuntime
from loom.embed.match import Matcher
from loom.embed.passages import passage_store, passage_vector_table
from loom.embed.provider import EmbeddingError
from loom.embed.watch import watch
from loom.expr import parse as parse_expr
from loom.governance import Policy
from loom.passages import search as passage_search
from loom.passages import split
from loom.passages.search import Hit, fuse, spread
from loom.passages.splitter import Passage

pytest.importorskip("duckdb", reason="needs the [duckdb] extra")
pa = pytest.importorskip("pyarrow", reason="needs the [iceberg] extra")

SPEC = """
objectType:
  apiName: Guide
  primaryKey: id
  title: name
  backing: { catalog: main, table: docs.guides }
  properties:
    - { name: id, type: string, column: guide_id, unique: true }
    - { name: name, type: string, column: name }
    - { name: team, type: string, column: team }
    - { name: body, type: string, column: body, nullable: true }
  searchable: [team]
  passages: body
---
action:
  apiName: removeGuide
  description: Remove a guide
  targetObjectType: Guide
  operation: delete
  parameters:
    - { name: guide, type: objectRef, objectType: Guide }
  effects:
    - deleteObject: { key: "{{ guide }}" }
"""

PETS = "# Pets\n\n## Dogs\n\nA hound needs a walk.\n\n## Cats\n\nA kitten sleeps all day.\n"
MONEY = "# Money\n\n## Refunds\n\nWe return the price.\n\n## Fees\n\nA charge for each order.\n"
SECRET = "# Plans\n\nThe puppy project, unannounced.\n"

MEANS = {"hound": 0, "puppy": 0, "canine": 0, "kitten": 1, "feline": 1, "return": 2, "reimbursement": 2, "charge": 3}


class Synonyms:
    model = "synonyms"
    dims = 5

    def __init__(self):
        self.read: list[str] = []
        self.down = False

    def embed(self, texts):
        if self.down:
            raise EmbeddingError("the model cannot be reached")
        self.read += texts
        out = []
        for text in texts:
            vector = [0.0] * 4 + [0.1]
            for word in re.findall(r"[a-z]+", text.lower()):
                if word in MEANS:
                    vector[MEANS[word]] += 1.0
            out.append(vector)
        return out


class Lake:
    """One table of guides and Loom's sidecars, held in memory behind the ports the code asks for."""

    name = "main"

    def __init__(self):
        self.tables = {
            "docs.guides": [
                {"guide_id": "pets", "name": "Pets", "team": "home", "body": PETS},
                {"guide_id": "money", "name": "Money", "team": "shop", "body": MONEY},
                {"guide_id": "secret", "name": "Plans", "team": "legal", "body": SECRET},
                {"guide_id": "blank", "name": "Blank", "team": "home", "body": None},
            ]
        }
        self.versions = {"docs.guides": 1}
        self.scans: list[str] = []
        self.commits: list[tuple] = []
        self.down = False

    def edit(self, key, **changes):
        for row in self.tables["docs.guides"]:
            if row["guide_id"] == key:
                row.update(changes)
        self.versions["docs.guides"] += 1

    def table_exists(self, table):
        return table in self.tables

    def current_snapshot_id(self, table):
        if self.down:
            raise CatalogError("the catalog cannot be reached")
        return self.versions.get(table)

    def scan(self, table, columns=None, predicates=(), limit=None):
        if self.down:
            raise CatalogError("the catalog cannot be reached")
        self.scans.append(table)
        types = {"vector": pa.list_(pa.float32()), "dims": pa.int32(), "embedded_at": pa.timestamp("us", tz="UTC")}
        rows = [r for r in self.tables[table] if all(r[c] == v for c, v in predicates)]
        names = columns or list(rows[0])
        return pa.table({c: pa.array([r[c] for r in rows], types.get(c, pa.string())) for c in names})

    def ensure_vectors(self, object_type, columns):
        self.tables.setdefault(vector_table(object_type), [])

    def merge_vectors(self, object_type, columns, rows, *, expect_snapshot_id):
        table = vector_table(object_type)
        if expect_snapshot_id != self.versions.get(table):
            raise ConcurrencyError("moved", table=table, expected=expect_snapshot_id, found=0)
        self.delete_vectors(object_type, {r["key"] for r in rows})
        self.tables[table] += [dict(r) for r in rows]

    def delete_vectors(self, object_type, keys):
        table = vector_table(object_type)
        if table in self.tables:
            self.tables[table] = [r for r in self.tables[table] if r["key"] not in set(keys)]
            self.versions[table] = self.versions.get(table, 0) + 1
            self.commits.append((table, sorted(keys)))

    @property
    def vectors(self):
        return self.tables.get(passage_vector_table("Guide"), [])

    # what a delete action asks for
    def ensure_log(self, columns): ...

    def append_edit(self, columns, row): ...

    def insert_row(self, *args, **kwargs): ...

    def replace_row(self, *args, **kwargs): ...

    def delete_row(self, table, key_column, key_value, *, expect_snapshot_id, commit_properties):
        self.tables[table] = [r for r in self.tables[table] if r[key_column] != key_value]


@pytest.fixture
def ontology(tmp_path):
    for i, part in enumerate(SPEC.split("---\n")):
        (tmp_path / f"{i}.yaml").write_text(textwrap.dedent(part))
    return build(tmp_path)[0]


@pytest.fixture
def lake():
    return Lake()


@pytest.fixture
def model():
    return Synonyms()


@pytest.fixture
def embedder(ontology, lake, model):
    return EmbedRuntime(ontology, {"main": lake}, model, passage_targets=("Guide",))


@pytest.fixture
def search(ontology, lake, model):
    """The served tool, with a model configured. It is handed no writer, as `loom serve` is not."""
    from loom.mcp.server import LoomMCPServer
    from loom.resolver import build_resolver

    def call(text, policies=(), **arguments):
        store = passage_store(ontology.object_types["Guide"], lake)
        assert store.writer is None
        resolver = build_resolver(ontology, LoomConfig(policies=policies, mcp=McpConfig()), {"main": lake})
        server = LoomMCPServer.from_resolver(resolver, matcher=Matcher(model, {}, {"Guide": store}))
        out, is_error = server.call("search_guide_passages", {"text": text, **arguments})
        return out if is_error else json.loads(out)

    return call


def headings(page):
    return [p["heading"] for p in page["passages"]]


# ---- searching -----------------------------------------------------------------------------------


def test_a_passage_is_found_by_what_it_means(embedder, search):
    embedder.reconcile()
    page = search("canine")
    assert page["searchedBy"] == ["words", "meaning"]
    assert page["passages"][0]["heading"] == "Pets > Dogs"
    assert "hound" in page["passages"][0]["text"]


def test_before_anything_is_embedded_the_words_decide_and_it_says_so(search):
    page = search("hound")
    assert (page["searchedBy"], headings(page)) == (["words"], ["Pets > Dogs"])


def test_a_model_that_cannot_be_reached_leaves_the_words(embedder, search, model, caplog):
    embedder.reconcile()
    model.down = True
    page = search("hound")
    assert (page["searchedBy"], headings(page)) == (["words"], ["Pets > Dogs"])
    assert "cannot be reached" in caplog.text


def test_a_filter_and_a_policy_narrow_what_is_ranked_by_meaning(embedder, search):
    embedder.reconcile()
    assert {p["key"] for p in search("canine")["passages"]} >= {"pets", "secret"}
    assert {p["key"] for p in search("canine", filter={"team": "legal"})["passages"]} == {"secret"}
    policy = Policy(name="own", object_type="Guide", rows=parse_expr("object.team != 'legal'"))
    governed = search("canine", policies=(policy,))
    assert governed["searchedBy"] == ["words", "meaning"]
    assert "secret" not in {p["key"] for p in governed["passages"]}


def test_an_edited_passage_is_not_found_by_what_it_used_to_say(embedder, search, lake):
    embedder.reconcile()
    lake.edit("pets", body=PETS.replace("A hound needs a walk.", "Nothing to see."))
    page = search("canine", filter={"team": "home"})
    assert "Pets > Dogs" not in headings(page)
    assert "Pets > Cats" in headings(page), "the passages nobody touched still count"


def test_vectors_of_another_model_are_not_compared(embedder, search, model):
    embedder.reconcile()
    model.model = "another"
    assert search("canine")["passages"] == []


def test_high_in_both_orders_beats_first_in_one():
    a, b, c = (Hit(k, None, Passage(0, "", 0, 1, k), 1) for k in "abc")
    assert [h.key for h in fuse([a, b], [c, b])] == ["b", "a", "c"]
    assert fuse([a, b], []) == [a, b]


def test_the_words_have_the_bigger_say():
    a, b = (Hit(k, None, Passage(0, "", 0, 1, k), 1) for k in "ab")
    assert [h.key for h in fuse([a], [b])] == ["a", "b"]
    assert [h.key for h in fuse([b], [a])] == ["b", "a"]


def test_a_document_does_not_fill_the_page_and_nothing_is_dropped():
    found = [Hit(k, None, Passage(n, "", 0, 1, k), 4) for k, n in [("a", 3), ("a", 0), ("a", 1), ("b", 0), ("a", 2)]]
    order = [(h.key, h.passage.position) for h in spread(found)]
    assert order == [("a", 3), ("a", 0), ("b", 0), ("a", 1), ("a", 2)]


# ---- keeping the vectors level -------------------------------------------------------------------


def test_each_passage_is_embedded_once_and_no_text_is_stored(embedder, lake, model):
    result = embedder.reconcile()
    assert (result.status, result.types) == (APPLIED, ())
    (did,) = result.passages
    texts = [p.text for body in (PETS, MONEY, SECRET) for p in split(body)]
    assert sorted(model.read) == sorted(texts) and did.embedded == len(texts) == len(lake.vectors)
    assert (did.documents_read, did.documents_without_text) == (4, 1)
    stored = json.dumps(lake.vectors, default=str)
    assert "hound" not in stored and "price" not in stored

    again = embedder.reconcile()
    assert not again.changed and again.passages[0].current == len(texts)
    assert len(model.read) == len(texts), "nothing changed, so nothing was paid for"


def test_editing_a_document_embeds_the_passage_that_changed(embedder, lake, model):
    embedder.reconcile()
    before = {r["source_hash"]: r for r in lake.vectors}
    model.read.clear()
    lake.edit("money", body="\n" + MONEY.replace("A charge for each order.", "A charge for each item."))
    planned = embedder.reconcile(dry_run=True).passages[0]
    did = embedder.reconcile().passages[0]
    assert [t for t in model.read] == ["## Fees\n\nA charge for each item."]
    assert (did.embedded, did.pruned) == (planned.embedded, planned.pruned) == (1, 1)
    after = {r["source_hash"]: r for r in lake.vectors}
    assert len(after) == len(before) and len(after.keys() - before.keys()) == 1
    assert all(after[h]["embedded_at"] == before[h]["embedded_at"] for h in after.keys() & before.keys())


@pytest.mark.parametrize("body", [None, "  \n"])
def test_a_document_that_loses_its_text_loses_its_vectors(embedder, lake, body):
    embedder.reconcile()
    lake.edit("pets", body=body)
    assert embedder.reconcile().passages[0].pruned == len(split(PETS))
    assert "pets" not in {r["key"] for r in lake.vectors}


def test_a_document_is_never_split_over_two_commits(embedder, lake, model, monkeypatch):
    monkeypatch.setattr("loom.embed.passages.BATCH_PASSAGES", 1)
    embedder.reconcile()
    assert [keys for _, keys in lake.commits] == [["pets"], ["money"], ["secret"]]


def test_what_was_written_before_a_failure_is_reported_and_kept(embedder, lake, model, monkeypatch):
    monkeypatch.setattr("loom.embed.passages.BATCH_PASSAGES", 1)
    embed = model.embed

    def second_time_down(texts):
        model.down = bool(model.read)
        return embed(texts)

    model.embed = second_time_down
    result = embedder.reconcile()
    assert (result.status, result.passages[0].embedded) == (FAILED, len(split(PETS)))
    assert {r["key"] for r in lake.vectors} == {"pets"}


def test_a_document_erased_while_the_model_works_does_not_come_back(embedder, lake, model):
    embedder.reconcile()
    lake.edit("pets", body=PETS + "\n## Fish\n\nQuiet.\n")
    embed = model.embed

    def meanwhile(texts):
        if len(texts) == 1 and "Fish" in texts[0]:
            lake.delete_vectors("Guide__passages", ["pets"])
        return embed(texts)

    model.embed = meanwhile
    result = embedder.reconcile()
    assert (result.status, result.failures[0].code) == (REFUSED, CONFLICT)
    assert "pets" not in {r["key"] for r in lake.vectors}


def test_another_model_is_refused_until_somebody_says_so(embedder, model, lake):
    embedder.reconcile()
    model.model = "another"
    assert embedder.reconcile().status == REFUSED
    did = embedder.reconcile(remodel=True).passages[0]
    assert did.embedded == did.pruned == len(lake.vectors)
    assert {r["model"] for r in lake.vectors} == {"another"}


def test_deleting_a_document_removes_its_vectors_first(ontology, embedder, lake):
    from loom.action import ActionRuntime

    embedder.reconcile()
    result = ActionRuntime(ontology=ontology, catalogs={"main": lake}).run("removeGuide", {"guide": "pets"})
    assert result.status == APPLIED
    assert "pets" not in {r["key"] for r in lake.vectors} and lake.vectors


# ---- keeping on doing it -------------------------------------------------------------------------


def run_watch(embedder, *between):
    """What `watch` yields, with one of `between` happening in each wait."""
    waits = iter(between)

    class Stop(Exception): ...

    def sleep(seconds):
        try:
            step = next(waits)
        except StopIteration:
            raise Stop from None
        step()

    out = []
    try:
        for result in watch(embedder, None, 60, sleep=sleep):
            out.append(result)
    except Stop:
        return out, False
    return out, True


def test_watching_embeds_what_changes_and_reads_nothing_otherwise(embedder, lake, model):
    seen = []

    def nothing():
        seen.append((len(lake.scans), len(model.read)))

    results, _ = run_watch(
        embedder, nothing, nothing, lambda: (nothing(), lake.edit("pets", body=PETS + "\nMore kitten.\n"))
    )
    assert [r.passages[0].embedded for r in results] == [5, 1]
    assert len(set(seen)) == 1, "two waits with no edit read nothing"


def test_watching_outlasts_a_lake_or_a_model_that_goes_away(embedder, lake, model):
    results, ended = run_watch(
        embedder,
        lambda: (lake.edit("pets", body="new hound"), setattr(model, "down", True)),
        lambda: setattr(model, "down", False),
        lambda: setattr(lake, "down", True),
        lambda: setattr(lake, "down", False),
    )
    assert [r.status for r in results] == [APPLIED, FAILED, APPLIED, FAILED] and not ended


def test_watching_stops_when_only_a_person_can_decide(embedder, model):
    embedder.reconcile()
    model.model = "another"
    results, ended = run_watch(embedder)
    assert ended and results[0].status == REFUSED


@pytest.fixture
def command(ontology, lake, model, tmp_path, monkeypatch, capsys):
    from loom import catalog
    from loom.cli import main
    from loom.embed import runtime

    (tmp_path / "loom.yaml").write_text(
        "catalogs:\n  main: { type: iceberg-rest, uri: http://x }\nmcp:\n  embedding: { provider: local, model: m }\n"
    )
    monkeypatch.setattr(catalog, "open_catalogs", lambda _config: {"main": lake})
    monkeypatch.setattr(runtime, "provider_for", lambda _config: model)

    def run(*arguments):
        code = main(["embed", str(tmp_path), *arguments])
        out = capsys.readouterr()
        return code, out.out, out.err

    return run


def test_the_command_says_what_it_did(command, lake):
    code, out, err = command("--yes")
    assert code == 0 and "Guide passages · ~ 5 to embed" in err and "applied · 5 embedded, 0 pruned" in err
    assert json.loads(out)["passages"][0]["passagesEmbedded"] == 5
    assert command("--type", "Guide", "--dry-run")[0] == 0
    assert "0 embedded" in command("--yes")[2]


def test_the_command_watches_until_it_is_stopped(command, monkeypatch, lake):
    def stop(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setitem(watch.__kwdefaults__, "sleep", stop)
    code, out, err = command("--yes", "--watch", "60")
    assert (code, out) == (0, "") and "every 60s" in err and "5 embedded" in err and len(lake.vectors) == 5


@pytest.mark.parametrize(
    "arguments, reason",
    [(["--watch", "5", "--dry-run"], "cannot be combined"), (["--watch", "5"], "needs --yes")],
)
def test_watching_is_refused_where_it_could_not_ask(command, monkeypatch, arguments, reason):
    monkeypatch.setattr("sys.stdin", open("/dev/null"))
    code, _, err = command(*arguments)
    assert code == 1 and reason in err


def test_the_banner_says_how_passages_are_searched(ontology):
    from loom.cli import _passage_mode
    from loom.config import EmbeddingConfig

    by_words = "\n".join(_passage_mode(LoomConfig(), ontology))
    assert "Guide.body by the words in it" in by_words and "embed" not in by_words
    configured = LoomConfig(mcp=McpConfig(embedding=EmbeddingConfig(model="m")))
    both = "\n".join(_passage_mode(configured, ontology))
    assert "by words, and by meaning via" in both and "--watch" in both


def test_an_engine_without_vectors_still_searches_words(embedder, search, monkeypatch):
    from dataclasses import replace

    from loom.query.engines.duckdb import DuckDBEngine

    embedder.reconcile()
    able = DuckDBEngine.capabilities
    monkeypatch.setattr(DuckDBEngine, "capabilities", lambda self: replace(able(self), vector_search=False))
    assert search("hound")["searchedBy"] == ["words"]


def test_the_merged_order_is_deep_enough_to_fill_the_longest_answer():
    assert passage_search.RANKED >= passage_search.MAX_PASSAGES
