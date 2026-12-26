"""`passages:` — finding the right part of a long document, and reading on from it.

Three layers, tested where each can go wrong: how a text is cut, how words are weighed, and the two
tools over a real engine, where a caller must see and count nothing a policy withholds.
"""

import json
import random
import textwrap

import pytest

from loom import build
from loom.config import LoomConfig, McpConfig
from loom.errors import SpecErrors
from loom.expr import parse as parse_expr
from loom.governance import Policy, PolicyError, bind_policies
from loom.passages import split, words
from loom.passages.splitter import TARGET

# ---- cutting a text ---------------------------------------------------------------------

GUIDE = """# Exports

Exports copy a workspace out.

## Limits

One export runs at a time.

```sh
# not a heading
loom export
```

## Formats
### CSV
Plain text, one row per line.
"""


def test_a_heading_starts_a_passage_and_the_headings_above_it_travel_along():
    assert [(p.position, p.heading) for p in split(GUIDE)] == [
        (0, "Exports"),
        (1, "Exports > Limits"),
        (2, "Exports > Formats > CSV"),
    ]


def test_a_comment_in_a_code_block_is_not_a_heading():
    assert "# not a heading" in split(GUIDE)[1].text


def _texts():
    yield from (GUIDE, "\n\n\n  \nfirst\n\n\n\nlast\n\n\n", "x" * 5000, "word " * 2000, "a\r\n\r\nb\r\n")
    yield "Sentence one is here. " * 300
    yield "# T\n\n" + "para. " * 190 + "\n\n" + "next. " * 190
    rng = random.Random(4)
    pieces = ["# h\n", "## Sub part\n", "\n", "\n\n", "Some words. ", "é漢字。", "```\n", "x" * 700, " \n", "- item\n"]
    for _ in range(200):
        yield "".join(rng.choices(pieces, k=rng.randint(1, 60)))


def test_nothing_is_lost_and_nothing_is_too_long():
    """The claim everything else rests on: passages are the text, cut up."""
    for text in _texts():
        passages = split(text)
        assert "".join(text[p.start : p.end] for p in passages) == (text if text.strip() else "")
        assert [p.position for p in passages] == list(range(len(passages)))
        assert all(p.text and p.text == text[p.start : p.end].strip() for p in passages)
        assert all(len(p.text) <= TARGET for p in passages)


def test_a_blank_text_has_no_passages():
    assert split("") == split(" \n\n ") == ()


def test_a_long_paragraph_is_cut_between_sentences():
    passages = split("This sentence is of a middling length. " * 100)
    assert len(passages) > 1 and all(p.text.endswith(".") for p in passages)


def test_a_heading_is_not_left_behind_by_the_paragraph_under_it():
    first = split("# Title\n\n" + "A sentence of words. " * 80)[0]
    assert first.text.startswith("# Title") and len(first.text) > TARGET // 2


# ---- weighing words ------------------------------------------------------------------------


def test_common_words_are_dropped_unless_they_are_all_there_is():
    assert words.terms("What is the refund limit for the EU?") == ("refund", "limit", "eu")
    assert words.terms("who is it") == ("who", "is", "it")
    assert words.terms("edit_id edit") == ("edit", "id")
    assert words.terms("?! …") == ()
    assert len(words.terms(" ".join(f"w{i}" for i in range(100)))) == words.MAX_TERMS


def test_a_rarer_word_counts_for_more_and_a_repeated_one_for_less_each_time():
    assert words.rarity(100, 1) > words.rarity(100, 50) > words.rarity(100, 100) > 0
    one, two, three = words.scores(["a x x", "a a x", "a a a"], {"a": 1.0})
    assert 0 < three - two < two - one
    assert words.scores(["b"], {"a": 1.0}) == [0]


# ---- the tools -------------------------------------------------------------------------------

DOCUMENT = """
objectType:
  apiName: Guide
  description: A written guide
  primaryKey: id
  title: name
  backing: { catalog: main, table: docs.guides }
  properties:
    - { name: id, type: string, column: guide_id, unique: true }
    - { name: name, type: string, column: name }
    - { name: team, type: string, column: team }
    - { name: body, type: string, column: body, nullable: true }
  searchable: [team, name]
  %s
"""


def _long(topic: str, filler: str) -> str:
    return f"# {topic}\n\n" + (filler + " ") * 400 + f"\n\n## Rare part\n\nThe {topic} answer is here.\n"


ROWS = [
    {"guide_id": "a", "name": "Refunds", "team": "sales", "body": _long("refund", "Ordinary words fill this.")},
    {"guide_id": "b", "name": "Shipping", "team": "sales", "body": _long("parcel", "Other words fill that.")},
    {"guide_id": "c", "name": "Secrets", "team": "legal", "body": "# Lawsuit\n\nThe refund lawsuit, in full."},
    {"guide_id": "d", "name": "Émigré café", "team": "sales", "body": "Une phrase sur l’ÉTÉ, et l'été encore."},
    {"guide_id": "e", "name": "Nothing yet", "team": "sales", "body": None},
]


class Catalog:
    """A catalog holding one table, which gives back what it is asked for and no less."""

    def __init__(self, rows=ROWS):
        self.rows = rows

    def table_exists(self, table):
        return True

    def scan(self, table, columns=None, predicates=(), limit=None):
        import pyarrow as pa

        columns = list(columns or self.rows[0])
        return pa.table({c: pa.array([r[c] for r in self.rows], pa.string()) for c in columns})


@pytest.fixture
def ontology(tmp_path):
    return _ontology(tmp_path)


def _ontology(tmp_path, extra="passages: body", more=""):
    (tmp_path / "guide.yaml").write_text(textwrap.dedent(DOCUMENT % extra))
    if more:
        (tmp_path / "more.yaml").write_text(textwrap.dedent(more))
    built, _ = build(tmp_path)
    return built


@pytest.fixture
def call(ontology):
    return _caller(ontology)


def _caller(ontology, *policies, rows=ROWS):
    pytest.importorskip("duckdb", reason="needs the [duckdb] extra")
    pytest.importorskip("pyarrow", reason="needs the [iceberg] extra")
    from loom.mcp.server import build_server

    server, _ = build_server(ontology, LoomConfig(policies=policies, mcp=McpConfig()), {"main": Catalog(rows)})

    def call(tool, **arguments):
        text, is_error = server.call(tool, arguments)
        return text if is_error else json.loads(text)

    return call


def test_a_search_returns_the_part_that_answers_and_not_the_document(call):
    page = call("search_guide_passages", text="What is the parcel answer?")
    best = page["passages"][0]
    assert (best["key"], best["title"], best["heading"]) == ("b", "Shipping", "parcel > Rare part")
    assert "The parcel answer is here." in best["text"] and len(best["text"]) < 100
    assert best["position"] == best["of"] - 1
    assert page["searchedBy"] == ["words"] and page["count"] == len(page["passages"])


def test_an_agent_can_read_on_from_a_result(call):
    best = call("search_guide_passages", text="refund answer")["passages"][0]
    page = call("list_guide_passages", key=best["key"], offset=best["position"] - 1)
    assert [p["position"] for p in page["passages"]] == [best["position"] - 1, best["position"]]
    assert page["passages"][-1]["text"] == best["text"]
    assert (page["total"], page["hasMore"], page["title"]) == (best["of"], False, "Refunds")


def test_a_document_read_from_the_start_is_all_there(call):
    got, offset = [], 0
    while True:
        page = call("list_guide_passages", key="a", limit=3, offset=offset)
        got += [p["text"] for p in page["passages"]]
        offset += page["count"]
        if not page["hasMore"]:
            break
    assert got == [p.text for p in split(ROWS[0]["body"])] and len(got) > 3


def test_words_are_whole_and_neither_case_nor_accents_get_in_the_way(call):
    assert call("search_guide_passages", text="par")["passages"] == []
    assert [p["key"] for p in call("search_guide_passages", text="été")["passages"]] == ["d"]
    assert [p["key"] for p in call("search_guide_passages", text="CAFÉ")["passages"]] == ["d"]


def test_a_filter_narrows_what_is_searched(call):
    assert {p["key"] for p in call("search_guide_passages", text="refund")["passages"]} == {"a", "c"}
    legal = call("search_guide_passages", text="refund", filter={"team": "legal"})
    assert {p["key"] for p in legal["passages"]} == {"c"}


def test_a_withheld_document_is_neither_found_nor_read_nor_counted(ontology):
    """Counted is the quiet one: how rare a word is must not depend on rows the caller cannot see."""
    from loom.resolver import build_resolver

    policy = Policy(name="own", object_type="Guide", rows=parse_expr("object.team == 'sales'"))
    call = _caller(ontology, policy)
    assert {p["key"] for p in call("search_guide_passages", text="refund lawsuit")["passages"]} == {"a"}
    assert call("list_guide_passages", key="c") == {
        **call("list_guide_passages", key="no-such-guide"), "key": "c",
    }
    governed = build_resolver(ontology, LoomConfig(policies=(policy,)), {"main": Catalog()})
    without = build_resolver(ontology, LoomConfig(), {"main": Catalog([r for r in ROWS if r["team"] == "sales"])})
    terms = ("refund", "lawsuit", "words")
    ranking = governed.rank_by_words("Guide", terms)
    assert ranking == without.rank_by_words("Guide", terms)
    assert (ranking.documents, ranking.holding) == (4, (1, 0, 2))


def test_a_doubled_key_does_not_let_a_withheld_row_through(ontology):
    """The ranked keys are joined back to the table, so a policy has to hold on both sides."""
    twin = {**ROWS[2], "guide_id": "a", "body": "refund, but secret"}
    policy = Policy(name="own", object_type="Guide", rows=parse_expr("object.team == 'sales'"))
    found = _caller(ontology, policy, rows=[*ROWS, twin])("search_guide_passages", text="refund")
    assert "secret" not in json.dumps(found)


def test_a_masked_title_is_neither_shown_nor_searched(ontology):
    call = _caller(ontology, Policy(name="hide", object_type="Guide", mask=("name",)))
    assert call("search_guide_passages", text="shipping")["passages"] == []
    page = call("search_guide_passages", text="parcel")
    assert page["masked"] == ["name"] and page["passages"][0]["title"] is None


def test_the_same_search_gives_the_same_answer(call):
    twice = [call("search_guide_passages", text="words fill refund", limit=50) for _ in range(2)]
    assert twice[0] == twice[1]


@pytest.mark.parametrize(
    "arguments, reason",
    [
        ({"text": "?!"}, "no letters or digits"),
        ({"text": "a", "limit": 51}, "limit must be from 1 to 50"),
        ({"text": "a", "filter": {"body": "x"}}, "not declared searchable"),
        ({}, "requires 'text'"),
    ],
)
def test_a_search_that_makes_no_sense_is_refused_in_a_sentence(call, arguments, reason):
    assert reason in call("search_guide_passages", **arguments)


def test_a_document_with_no_text_is_found_and_empty(call):
    page = call("list_guide_passages", key="e")
    assert (page["found"], page["total"], page["passages"]) == (True, 0, [])


# ---- the declaration ----------------------------------------------------------------------------


def test_only_a_type_that_asks_gets_the_tools(tmp_path):
    from loom.mcp.registry import build_tools
    from loom.resolver import bind_reads

    config = LoomConfig(mcp=McpConfig())
    with_it = bind_reads(_ontology(tmp_path), config, {"main": Catalog()}).announcing()
    without = bind_reads(_ontology(tmp_path, ""), config, {"main": Catalog()}).announcing()
    before, after = ([t.name for t in build_tools(r)] for r in (without, with_it))
    assert [n for n in after if n not in before] == ["search_guide_passages", "list_guide_passages"]


@pytest.mark.parametrize(
    "extra, reason",
    [
        ("passages: bodyy", "passages property 'bodyy' is not a declared property"),
        ("passages: [body]", "a name and not a list"),
        ("passages: ''", "must be the name of one string property"),
    ],
)
def test_a_declaration_that_cannot_work_is_refused(tmp_path, extra, reason):
    with pytest.raises(SpecErrors, match=reason):
        _ontology(tmp_path, extra)


def test_only_a_string_can_be_read_in_passages(tmp_path):
    text = (DOCUMENT % "passages: body").replace("name: body, type: string", "name: body, type: int")
    (tmp_path / "guide.yaml").write_text(textwrap.dedent(text))
    with pytest.raises(SpecErrors, match="passages property 'body' is int"):
        build(tmp_path)


def test_two_types_may_not_generate_one_tool_name(tmp_path):
    other = """
    objectType:
      apiName: GuidePassages
      primaryKey: id
      backing: { catalog: main, table: docs.other }
      properties:
        - { name: id, type: string, column: id, unique: true }
    """
    with pytest.raises(SpecErrors, match="'search_guide_passages' and 'list_guide_passages'"):
        _ontology(tmp_path, more=other)
    assert _ontology(tmp_path, "", more=other)


def test_the_text_cannot_be_masked(ontology):
    with pytest.raises(PolicyError, match="its passages property"):
        bind_policies(ontology, [Policy(name="hide", object_type="Guide", mask=("body",))])


def test_an_engine_that_cannot_rank_words_is_refused(ontology):
    from loom.negotiate import CapabilityError, check_capabilities
    from loom.query.engine import Capabilities

    with pytest.raises(CapabilityError, match="Guide.body"):
        check_capabilities(ontology, Capabilities(name="plain"))
    check_capabilities(ontology, Capabilities(name="able", word_ranking=True))


# ---- the dev command ------------------------------------------------------------------------------


@pytest.fixture
def query(ontology, tmp_path, monkeypatch, capsys):
    pytest.importorskip("duckdb", reason="needs the [duckdb] extra")
    pytest.importorskip("pyarrow", reason="needs the [iceberg] extra")
    from loom import catalog
    from loom.cli import main

    (tmp_path / "loom.yaml").write_text("catalogs:\n  main: { type: iceberg-rest, uri: http://x }\n")
    monkeypatch.setattr(catalog, "open_catalogs", lambda _config: {"main": Catalog()})

    def run(*arguments):
        code = main(["query", "Guide", str(tmp_path), *arguments])
        out = capsys.readouterr()
        return json.loads(out.out) if code == 0 else out.err

    return run


def test_the_dev_command_shows_what_the_tools_show(query, call):
    found = query("--passages", "refund answer", "--filter", "team=sales")
    assert found == call("search_guide_passages", text="refund answer", filter={"team": "sales"})["passages"]
    read = query("--key", "a", "--passages", "--offset", "1", "--limit", "2")
    assert read == call("list_guide_passages", key="a", offset=1, limit=2)["passages"]


@pytest.mark.parametrize(
    "arguments, reason",
    [
        (["--passages"], "needs the text to look for"),
        (["--passages", "x", "--key", "a"], "takes no text with --key"),
        (["--passages", "x", "--match", "y"], "cannot be combined"),
        (["--passages", "x", "--offset", "1"], "a search has no pages"),
    ],
)
def test_flags_that_do_not_go_together_are_refused(query, arguments, reason):
    assert reason in query(*arguments)
